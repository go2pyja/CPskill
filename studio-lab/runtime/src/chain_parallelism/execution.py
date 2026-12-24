"""业务单元失败与检查点恢复的共同边界。"""


class UnitFailed(RuntimeError):
    """保留失败产物供记录器保存，同时让 LangGraph 留下待重试节点。"""

    def __init__(self, message: str, output: dict | None = None):
        """初始化失败；param output 为失败节点已生成的审计增量。"""
        super().__init__(message)
        self.output = output or {}
