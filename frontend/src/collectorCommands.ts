export const COLLECTOR_IMAGE = 'ghcr.io/ayfwq/oncall-collector:latest'
export const NODE_EXPORTER_IMAGE = 'quay.io/prometheus/node-exporter:v1.12.1'
export const DCGM_EXPORTER_IMAGE = 'nvcr.io/nvidia/k8s/dcgm-exporter:4.6.0-4.8.3-distroless'
export const CADVISOR_IMAGE = 'ghcr.io/google/cadvisor:0.55.1'

export function shellQuote(value: string): string {
  return `'${value.replace(/'/g, `'"'"'`)}'`
}

export function nodeExporterInstallCommand(): string {
  return [
    `docker pull ${NODE_EXPORTER_IMAGE}`,
    `(docker rm -f oncall-node-exporter >/dev/null 2>&1 || true)`,
    `docker run -d --name oncall-node-exporter --restart unless-stopped --network host --pid host -v "/:/host:ro,rslave" ${NODE_EXPORTER_IMAGE} --path.rootfs=/host`,
    `echo '系统指标采集器安装命令执行成功，请继续运行验证命令'`,
  ].join(' && ')
}

export function nodeExporterVerifyCommand(): string {
  return `curl --fail --silent --show-error --connect-timeout 5 --max-time 10 http://127.0.0.1:9100/metrics | grep -q '^node_exporter_build_info' && echo '系统指标采集器安装成功' || { echo '系统指标采集器安装失败'; exit 1; }`
}

export function nodeExporterRemoveCommand(): string {
  return `if ! command -v docker >/dev/null 2>&1; then echo '系统指标采集器删除失败：未找到 Docker'; exit 1; fi && (docker rm -f oncall-node-exporter >/dev/null 2>&1 || true) && if docker ps -a --format '{{.Names}}' | grep -Fxq 'oncall-node-exporter'; then echo '系统指标采集器删除失败'; exit 1; else echo '系统指标采集器删除成功'; fi`
}

export function gpuExporterInstallCommand(): string {
  return [
    `docker pull ${DCGM_EXPORTER_IMAGE}`,
    `(docker rm -f oncall-dcgm-exporter >/dev/null 2>&1 || true)`,
    `docker run -d --name oncall-dcgm-exporter --restart unless-stopped --gpus all --cap-add SYS_ADMIN -p 9400:9400 ${DCGM_EXPORTER_IMAGE}`,
    `echo 'GPU 采集器安装命令执行成功，请继续运行验证命令'`,
  ].join(' && ')
}

export function gpuExporterVerifyCommand(): string {
  return `curl --fail --silent --show-error --connect-timeout 5 --max-time 10 http://127.0.0.1:9400/metrics | grep -q '^DCGM_FI_DEV_GPU_UTIL' && echo 'GPU 采集器安装成功' || { echo 'GPU 采集器安装失败，请检查 NVIDIA 驱动和容器日志'; exit 1; }`
}

export function gpuExporterRemoveCommand(): string {
  return `if ! command -v docker >/dev/null 2>&1; then echo 'GPU 采集器删除失败：未找到 Docker'; exit 1; fi && (docker rm -f oncall-dcgm-exporter >/dev/null 2>&1 || true) && if docker ps -a --format '{{.Names}}' | grep -Fxq 'oncall-dcgm-exporter'; then echo 'GPU 采集器删除失败'; exit 1; else echo 'GPU 采集器删除成功'; fi`
}

export function cadvisorInstallCommand(): string {
  return [
    `docker pull ${CADVISOR_IMAGE}`,
    `(docker rm -f oncall-cadvisor >/dev/null 2>&1 || true)`,
    `docker run -d --name oncall-cadvisor --restart unless-stopped --privileged --device=/dev/kmsg -p 8080:8080 -v /:/rootfs:ro -v /var/run:/var/run:ro -v /sys:/sys:ro -v /var/lib/docker/:/var/lib/docker:ro -v /dev/disk/:/dev/disk:ro $(if [ -S /run/containerd/containerd.sock ]; then printf '%s' '-v /run/containerd:/run/containerd:ro'; fi) ${CADVISOR_IMAGE}`,
    `for i in $(seq 1 10); do if curl --fail --silent --show-error --connect-timeout 2 --max-time 3 http://127.0.0.1:8080/metrics | grep -q '^container_'; then echo 'cAdvisor 安装成功'; exit 0; fi; sleep 1; done; echo 'cAdvisor 启动失败，最近日志如下：'; docker logs --tail=80 oncall-cadvisor; exit 1`,
  ].join(' && ')
}

export function cadvisorVerifyCommand(): string {
  return `curl --fail --silent --show-error --connect-timeout 5 --max-time 10 http://127.0.0.1:8080/metrics | grep -q '^container_' && echo 'cAdvisor 安装成功' || { echo 'cAdvisor 安装失败'; exit 1; }`
}

export function cadvisorRemoveCommand(): string {
  return `if ! command -v docker >/dev/null 2>&1; then echo 'cAdvisor 删除失败：未找到 Docker'; exit 1; fi && (docker rm -f oncall-cadvisor >/dev/null 2>&1 || true) && if docker ps -a --format '{{.Names}}' | grep -Fxq 'oncall-cadvisor'; then echo 'cAdvisor 删除失败'; exit 1; else echo 'cAdvisor 删除成功'; fi`
}

export function collectorInstallCommand(token: string): string {
  const safeToken = shellQuote(token || '<页面自动生成的Token>')
  return [
    `docker pull ${COLLECTOR_IMAGE}`,
    `(docker rm -f oncall-collector >/dev/null 2>&1 || true)`,
    `docker run -d --name oncall-collector --restart unless-stopped -p 9910:9910 -e ONCALL_COLLECTOR_TOKEN=${safeToken} -v /var/run/docker.sock:/var/run/docker.sock:ro ${COLLECTOR_IMAGE}`,
    `echo 'Collector 安装命令执行成功，请继续运行验证命令'`,
  ].join(' && ')
}

export function collectorVerifyCommand(token: string): string {
  return `curl --fail --silent --show-error --connect-timeout 5 --max-time 10 --header ${shellQuote(`X-Oncall-Token: ${token || '<页面自动生成的Token>'}`)} http://127.0.0.1:9910/health | grep -Eq '"ok"[[:space:]]*:[[:space:]]*true' && echo 'Collector 安装成功' || { echo 'Collector 安装失败'; exit 1; }`
}

export function collectorRemoveCommand(): string {
  return `if ! command -v docker >/dev/null 2>&1; then echo 'Collector 删除失败：未找到 Docker'; exit 1; fi && (docker rm -f oncall-collector >/dev/null 2>&1 || true) && if docker ps -a --format '{{.Names}}' | grep -Fxq 'oncall-collector'; then echo 'Collector 删除失败'; exit 1; else echo 'Collector 删除成功'; fi`
}
