from chain_parallelism.orchestration.state import TaskState


class VideoState(TaskState, total=False):
    video_job: dict
