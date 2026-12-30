import os
import subprocess


class FfmpegHelper:

    @staticmethod
    def get_thumb_image_from_video(video_path, image_path, frames="00:03:01"):
        """从视频截取单帧，保留已经存在的缩略图。"""
        if not video_path or not image_path:
            return False
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-n", "-ss", frames,
             "-i", video_path, "-frames:v", "1", "-f", "image2", image_path],
            timeout=120,
        )
        # 超出视频时长时 FFmpeg 可能成功退出但没有生成图片。
        return result.returncode == 0 and os.path.isfile(image_path) and os.path.getsize(image_path) > 0
