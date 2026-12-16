"""Cooperative controls shared by download threads and the async task queue."""
import threading


class DownloadPaused(Exception):
    """The engine has stopped touching its staging files and may be resumed."""


class DuplicateDownload(Exception):
    def __init__(self, task_id):
        self.task_id = task_id
        super().__init__('该作品已有任务，已跳过重复下载')


class DownloadControl:
    def __init__(self, on_note=None, on_identity=None, *, expected_images=0):
        self.event = threading.Event()
        self.on_note = on_note
        self.on_identity = on_identity
        self.expected_images = expected_images

    def pause(self):
        self.event.set()

    def checkpoint(self):
        if self.event.is_set():
            raise DownloadPaused('下载已暂停，可继续')

    def note(self, message):
        if self.on_note:
            self.on_note(message)

    def identify(self, platform, media_id):
        self.checkpoint()
        if self.on_identity and media_id:
            self.on_identity(platform, str(media_id))


def control_for(progress_cb):
    return getattr(progress_cb, 'control', None) or DownloadControl()
