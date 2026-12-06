from __future__ import annotations

import time
from typing import Any

import httpx
from prometheus_client.parser import text_string_to_metric_families

from oncall.application.dtos import MonitoredServerDTO
from oncall.integrations.base import CollectResult


def _samples(text: str) -> list[Any]:
    return [sample for family in text_string_to_metric_families(text) for sample in family.samples]


def _one(samples: list[Any], name: str, **labels: str) -> float | None:
    for sample in samples:
        if sample.name == name and all(sample.labels.get(k) == v for k, v in labels.items()):
            return float(sample.value)
    return None


def _sum(samples: list[Any], name: str, *, skip_label: tuple[str, set[str]] | None = None) -> float:
    total = 0.0
    for sample in samples:
        if sample.name != name:
            continue
        if skip_label and sample.labels.get(skip_label[0], "") in skip_label[1]:
            continue
        total += float(sample.value)
    return total


def _connection_error(exc: Exception) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "connection timed out"
    if isinstance(exc, httpx.ConnectError):
        return "connection failed"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return str(exc).strip() or exc.__class__.__name__


class ServerExportersIntegration:
    """Collect host and optional NVIDIA GPU metrics from remote exporters."""

    name = "server"

    def __init__(
        self,
        server: MonitoredServerDTO | None,
        *,
        compose_project: str | None = None,
        compose_services: list[str] | None = None,
    ):
        self.server = server
        self.compose_project = compose_project
        self.compose_services = set(compose_services or [])

    async def _scrape(self, url: str) -> tuple[list[Any], int]:
        # Monitoring targets must be reached directly. Inheriting HTTP_PROXY can
        # make an unreachable private/loopback URL appear healthy by scraping a
        # completely different exporter through the proxy.
        async with httpx.AsyncClient(timeout=6.0, follow_redirects=True, trust_env=False) as client:
            response = await client.get(url)
            response.raise_for_status()
        return _samples(response.text), len(response.content)

    @staticmethod
    def _node_signals(samples: list[Any]) -> tuple[dict[str, float], dict[str, Any]]:
        modes: dict[str, float] = {}
        for sample in samples:
            if sample.name == "node_cpu_seconds_total":
                mode = sample.labels.get("mode", "unknown")
                modes[mode] = modes.get(mode, 0.0) + float(sample.value)
        total_cpu = sum(modes.values())
        if total_cpu <= 0:
            raise ValueError("endpoint is reachable but does not contain Node Exporter CPU metrics")
        idle_cpu = modes.get("idle", 0.0) + modes.get("iowait", 0.0)
        cpu_percent = (1.0 - idle_cpu / total_cpu) * 100.0 if total_cpu > 0 else 0.0

        memory_total = _one(samples, "node_memory_MemTotal_bytes") or 0.0
        memory_available = _one(samples, "node_memory_MemAvailable_bytes")
        if memory_available is None:
            memory_available = sum(
                _one(samples, key) or 0.0
                for key in (
                    "node_memory_MemFree_bytes",
                    "node_memory_Buffers_bytes",
                    "node_memory_Cached_bytes",
                )
            )
        memory_percent = (
            (1.0 - memory_available / memory_total) * 100.0 if memory_total > 0 else 0.0
        )

        filesystems: dict[tuple[str, str, str], dict[str, float | str]] = {}
        for sample in samples:
            if sample.name not in {"node_filesystem_size_bytes", "node_filesystem_avail_bytes"}:
                continue
            labels = sample.labels
            if labels.get("fstype") in {"tmpfs", "overlay", "rootfs"}:
                continue
            key = (labels.get("device", ""), labels.get("fstype", ""), labels.get("mountpoint", ""))
            row = filesystems.setdefault(
                key, {"device": key[0], "fstype": key[1], "mountpoint": key[2]}
            )
            row["size" if sample.name == "node_filesystem_size_bytes" else "available"] = float(
                sample.value
            )
        usable_filesystems = [
            row
            for row in filesystems.values()
            if float(row.get("size", 0.0)) > 0 and "available" in row
        ]
        fullest_filesystem = max(
            usable_filesystems,
            key=lambda row: 1.0 - float(row["available"]) / float(row["size"]),
            default=None,
        )

        ignored_devices = {"lo"}
        counters = {
            "ts": time.time(),
            "cpu_total_seconds": total_cpu,
            "cpu_idle_seconds": idle_cpu,
            "disk_read_bytes": _sum(
                samples, "node_disk_read_bytes_total", skip_label=("device", {"loop0"})
            ),
            "disk_write_bytes": _sum(
                samples, "node_disk_written_bytes_total", skip_label=("device", {"loop0"})
            ),
            "net_rx_bytes": _sum(
                samples, "node_network_receive_bytes_total", skip_label=("device", ignored_devices)
            ),
            "net_tx_bytes": _sum(
                samples, "node_network_transmit_bytes_total", skip_label=("device", ignored_devices)
            ),
        }
        signals = {
            "host.exporter.up": 1.0,
            "host.cpu.percent": max(0.0, min(100.0, cpu_percent)),
            "host.memory.percent": max(0.0, min(100.0, memory_percent)),
            "host.memory.available_bytes": memory_available,
            "host.disk.read_bytes_per_sec": 0.0,
            "host.disk.write_bytes_per_sec": 0.0,
            "host.net.rx_bytes_per_sec": 0.0,
            "host.net.tx_bytes_per_sec": 0.0,
            "host.load.1m": _one(samples, "node_load1") or 0.0,
        }
        if fullest_filesystem:
            size = float(fullest_filesystem["size"])
            available = float(fullest_filesystem["available"])
            disk_percent = (1.0 - available / size) * 100.0
            signals.update(
                {
                    "host.disk.usage_percent": max(0.0, min(100.0, disk_percent)),
                    "host.disk.free_bytes": available,
                }
            )
        resources = {
            "cpu_count": len(
                {s.labels.get("cpu") for s in samples if s.name == "node_cpu_seconds_total"}
            ),
            "boot_time": _one(samples, "node_boot_time_seconds"),
            "counters": counters,
            "disk_mountpoint": (
                str(fullest_filesystem["mountpoint"]) if fullest_filesystem else None
            ),
        }
        return signals, resources

    @staticmethod
    def _container_signals(
        samples: list[Any],
        *,
        compose_project: str | None = None,
        compose_services: set[str] | None = None,
    ) -> tuple[dict[str, float], dict[str, Any]]:
        container_samples = [sample for sample in samples if sample.name.startswith("container_")]
        if compose_project:
            container_samples = [
                sample
                for sample in container_samples
                if sample.labels.get("container_label_com_docker_compose_project")
                == compose_project
                and (
                    not compose_services
                    or sample.labels.get("container_label_com_docker_compose_service")
                    in compose_services
                )
            ]
        if not container_samples:
            raise ValueError(
                "endpoint is reachable but does not contain cAdvisor metrics for the configured Compose project"
            )
        container_names = {
            sample.labels.get("name") for sample in container_samples if sample.labels.get("name")
        }
        compose_projects = {
            sample.labels["container_label_com_docker_compose_project"]
            for sample in container_samples
            if sample.name in {"container_cpu_usage_seconds_total", "container_memory_working_set_bytes"}
            and sample.labels.get("container_label_com_docker_compose_project")
        }
        compose_services = {
            sample.labels["container_label_com_docker_compose_service"]
            for sample in container_samples
            if sample.name in {"container_cpu_usage_seconds_total", "container_memory_working_set_bytes"}
            and sample.labels.get("container_label_com_docker_compose_service")
        }
        def belongs_to_container(sample: Any) -> bool:
            labels = sample.labels
            return bool(
                labels.get("container_label_com_docker_compose_project")
                or labels.get("container_label_com_docker_compose_service")
                or (labels.get("name") and labels.get("id", "/") != "/")
            )

        capabilities = {
            "cpu": any(
                x.name == "container_cpu_usage_seconds_total" and belongs_to_container(x)
                for x in container_samples
            ),
            "memory": any(
                x.name == "container_memory_working_set_bytes" and belongs_to_container(x)
                for x in container_samples
            ),
            "disk": any(
                x.name == "container_fs_usage_bytes" and belongs_to_container(x)
                for x in container_samples
            ),
        }
        return (
            {
                "container.exporter.up": 1.0,
                "container.metrics.available": 1.0,
                "container.count": float(len(container_names)),
            },
            {
                "metric_samples": len(container_samples),
                "containers": sorted(container_names),
                "compose_projects": sorted(compose_projects),
                "compose_services": sorted(compose_services),
                "capabilities": capabilities,
            },
        )

    @staticmethod
    def _gpu_signals(
        samples: list[Any],
    ) -> tuple[dict[str, float], dict[str, dict[str, float]], dict[str, Any]]:
        gpu_metric_names = {
            "nvidia_smi_gpu_info",
            "DCGM_FI_DEV_GPU_UTIL",
            "nvidia_smi_utilization_gpu_ratio",
            "DCGM_FI_DEV_FB_USED",
            "DCGM_FI_DEV_FB_FREE",
            "nvidia_smi_memory_used_bytes",
            "nvidia_smi_memory_total_bytes",
            "DCGM_FI_DEV_GPU_TEMP",
            "nvidia_smi_temperature_gpu",
            "DCGM_FI_DEV_POWER_USAGE",
            "nvidia_smi_power_draw_watts",
        }
        devices: dict[str, dict[str, Any]] = {}
        for sample in samples:
            name = sample.name
            # Exporters also publish scrape-health and collector metrics. Those
            # have no GPU identity and must not create a synthetic "GPU 0".
            if name not in gpu_metric_names:
                continue
            key = (
                sample.labels.get("UUID")
                or sample.labels.get("gpu")
                or sample.labels.get("uuid")
                or sample.labels.get("Hostname")
                or "0"
            )
            row = devices.setdefault(
                key,
                {
                    "id": key,
                    "name": sample.labels.get("modelName")
                    or sample.labels.get("model")
                    or "NVIDIA GPU",
                },
            )
            if name == "nvidia_smi_gpu_info":
                row["name"] = sample.labels.get("name") or row["name"]
            elif name == "DCGM_FI_DEV_GPU_UTIL":
                row["utilization_percent"] = float(sample.value)
            elif name == "nvidia_smi_utilization_gpu_ratio":
                row["utilization_percent"] = float(sample.value) * 100.0
            elif name == "DCGM_FI_DEV_FB_USED":
                row["memory_used_bytes"] = float(sample.value) * 1024 * 1024
            elif name == "DCGM_FI_DEV_FB_FREE":
                row["memory_free_bytes"] = float(sample.value) * 1024 * 1024
            elif name == "nvidia_smi_memory_used_bytes":
                row["memory_used_bytes"] = float(sample.value)
            elif name == "nvidia_smi_memory_total_bytes":
                row["memory_total_bytes"] = float(sample.value)
            elif name == "DCGM_FI_DEV_GPU_TEMP":
                row["temperature_celsius"] = float(sample.value)
            elif name == "nvidia_smi_temperature_gpu":
                row["temperature_celsius"] = float(sample.value)
            elif name == "DCGM_FI_DEV_POWER_USAGE":
                row["power_watts"] = float(sample.value)
            elif name == "nvidia_smi_power_draw_watts":
                row["power_watts"] = float(sample.value)
        resource_signals: dict[str, dict[str, float]] = {}
        rows = []
        for key, row in devices.items():
            used = float(row.get("memory_used_bytes", 0.0))
            total = float(row.get("memory_total_bytes", 0.0))
            free = float(row.get("memory_free_bytes", 0.0))
            capacity = total or used + free
            memory_percent = used / capacity * 100.0 if capacity > 0 else 0.0
            row["memory_percent"] = memory_percent
            rows.append(row)
            resource_signals[f"gpu:{key}"] = {
                "host.gpu.utilization_percent": float(row.get("utilization_percent", 0.0)),
                "host.gpu.memory_percent": memory_percent,
                "host.gpu.temperature_celsius": float(row.get("temperature_celsius", 0.0)),
                "host.gpu.power_watts": float(row.get("power_watts", 0.0)),
            }
        if not rows:
            raise ValueError("endpoint is reachable but does not contain DCGM GPU metrics")
        signals = {
            "host.gpu.exporter.up": 1.0,
            "host.gpu.available": 1.0,
            "host.gpu.utilization_percent": sum(
                float(x.get("utilization_percent", 0.0)) for x in rows
            )
            / len(rows),
            "host.gpu.memory_percent": max(float(x.get("memory_percent", 0.0)) for x in rows),
            "host.gpu.temperature_celsius": max(
                float(x.get("temperature_celsius", 0.0)) for x in rows
            ),
            "host.gpu.power_watts": sum(float(x.get("power_watts", 0.0)) for x in rows),
        }
        return signals, resource_signals, {"available": True, "devices": rows}

    async def collect(self) -> CollectResult:
        if self.server is None or not self.server.enabled:
            return CollectResult(name=self.name, ok=True, resources={"configured": False})
        signals: dict[str, float] = {}
        resource_signals: dict[str, dict[str, float]] = {}
        resources: dict[str, Any] = {
            "configured": True,
            "server_id": str(self.server.id),
            "server_name": self.server.name,
        }
        errors: list[str] = []
        try:
            node_samples, size = await self._scrape(self.server.node_metrics_url)
            node_signals, node_resources = self._node_signals(node_samples)
            signals.update(node_signals)
            resources["node"] = {
                "ok": True,
                "url": self.server.node_metrics_url,
                "bytes": size,
                **node_resources,
            }
        except Exception as exc:  # noqa: BLE001
            signals["host.exporter.up"] = 0.0
            detail = _connection_error(exc)
            errors.append(f"Node Exporter: {detail}")
            resources["node"] = {"ok": False, "url": self.server.node_metrics_url, "error": detail}

        try:
            container_samples, size = await self._scrape(self.server.container_metrics_url)
            container_signals, container_resources = self._container_signals(
                container_samples,
                compose_project=self.compose_project,
                compose_services=self.compose_services,
            )
            signals.update(container_signals)
            resources["container"] = {
                "ok": True,
                "url": self.server.container_metrics_url,
                "bytes": size,
                **container_resources,
            }
        except Exception as exc:  # noqa: BLE001
            signals["container.exporter.up"] = 0.0
            detail = _connection_error(exc)
            errors.append(f"cAdvisor: {detail}")
            resources["container"] = {
                "ok": False,
                "url": self.server.container_metrics_url,
                "error": detail,
            }

        if self.server.gpu_metrics_url:
            try:
                gpu_samples, size = await self._scrape(self.server.gpu_metrics_url)
                gpu_signals, gpu_resources, gpu_meta = self._gpu_signals(gpu_samples)
                signals.update(gpu_signals)
                resource_signals.update(gpu_resources)
                resources["gpu"] = {
                    "ok": True,
                    "url": self.server.gpu_metrics_url,
                    "bytes": size,
                    **gpu_meta,
                }
            except Exception as exc:  # noqa: BLE001
                signals["host.gpu.exporter.up"] = 0.0
                detail = _connection_error(exc)
                errors.append(f"DCGM Exporter: {detail}")
                resources["gpu"] = {
                    "ok": False,
                    "url": self.server.gpu_metrics_url,
                    "error": detail,
                }
        else:
            resources["gpu"] = {"configured": False}
        return CollectResult(
            name=self.name,
            ok=not errors,
            signals=signals,
            resource_signals=resource_signals,
            resources=resources,
            error="; ".join(errors) or None,
        )
