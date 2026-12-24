"""业务异常，由 HTTP 和 Runtime 适配层转换为各自的响应。"""


class TaskError(Exception):
    """任务业务异常的基类。"""

    pass


class SessionConflict(TaskError, ValueError):
    """当前会话状态或任务标识与请求操作冲突。"""

    pass


class TaskNotFound(TaskError):
    """请求的会话或任务资源不存在。"""

    pass


class ResourceForbidden(TaskError):
    """资源不属于当前会话或不符合访问规则。"""

    pass


class ResourceUnavailable(TaskError):
    """资源暂时无法从存储服务读取。"""

    pass


class InvalidResource(TaskError):
    """资源内容或访问参数不符合业务要求。"""

    pass


class DuplicateTask(ValueError):
    """存储中已存在该会话，或其任务标识已被占用。"""
