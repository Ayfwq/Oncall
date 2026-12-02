"""Fixture-side adapter. Give the agent methods, never the fixture or gold files."""
from copy import deepcopy


class Replay:
    def __init__(self, case):
        self._case = case
        self.trace = []

    @property
    def alert(self):
        return deepcopy(self._case["alert"])

    def query(self, tool, *, environment, window):
        alert = self._case["alert"]
        args = {"environment": environment, "window": window}
        if environment != alert["environment"] or window != alert["window"]:
            self.trace.append({"event": "tool_miss", "tool": tool, "args": args})
            return {"status": "unavailable", "text": "该范围没有模拟回包"}
        record = self._case["tools"][tool]
        status = record.get("status", "ok")
        self.trace.append({"event": "tool_result", "tool": tool, "args": args,
                           "ref": record["id"], "status": status})
        return {"status": status, **record}

    def deliver(self, report):
        self.trace.append({"event": "report_delivered"})
        return {"id": self._case["id"], "trace": deepcopy(self.trace), "report": report}
