"""Image execution input with the shared task artifact reducer."""

from chain_parallelism.orchestration.state import TaskState


class MediaState(TaskState, total=False):
    image_job: dict
