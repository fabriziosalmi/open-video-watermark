import cv2
import imageio_ffmpeg
import numpy as np
import os
import logging
import subprocess
import time
from typing import Callable, Optional, Dict, Any, Tuple
from pathlib import Path

logger = logging.getLogger(__name__)

# OpenCV writes MPEG-4 video, which these containers do not accept: the
# processed video is an MP4.
CONTAINERS_WRITTEN_AS_MP4 = {'.flv', '.webm'}

# A longer pause between two frames is taken as a broken timestamp
MAX_PAUSE_SECONDS = 60


def output_extension(input_extension: str) -> str:
    """Extension of the processed video for an input with the given extension"""
    if input_extension.lower() in CONTAINERS_WRITTEN_AS_MP4:
        return '.mp4'
    return input_extension


def _run_ffmpeg(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), '-hide_banner', '-nostdin', '-y', *args],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors='replace'
    )


def has_audio(video_path: str) -> bool:
    """Tell whether a file has at least one audio stream"""
    # Without an output ffmpeg lists the streams and exits with an error.
    listing = _run_ffmpeg('-protocol_whitelist', 'file', '-i', video_path).stderr
    return any(line.lstrip().startswith('Stream #') and ' Audio: ' in line
               for line in listing.splitlines())


def add_audio(silent_path: str, source_path: str, output_path: str) -> None:
    """
    Write output_path with the video of silent_path and all the audio of source_path

    The video is never encoded again, as that would weaken the watermark. The
    audio is copied, or encoded when the container does not accept it as it is.
    """
    result = None
    for audio_codec in (['-c:a', 'copy'], []):
        result = _run_ffmpeg(
            '-protocol_whitelist', 'file', '-i', silent_path,
            '-protocol_whitelist', 'file', '-i', source_path,
            '-map', '0:v:0', '-map', '1:a', '-c:v', 'copy', *audio_codec, output_path
        )
        if result.returncode == 0:
            return
    if os.path.exists(output_path):
        os.remove(output_path)
    raise RuntimeError(f"ffmpeg could not add the audio: {result.stderr.strip()[-500:]}")


class VideoProcessor:
    """
    Video processing class for embedding watermarks in video files.
    Handles frame-by-frame processing with progress tracking.
    """
    
    def __init__(self):
        self.supported_codecs = ['mp4v', 'XVID', 'MJPG', 'X264']
        self.max_resolution = (3840, 2160)  # 4K max
        self.min_resolution = (320, 240)    # Minimum viable resolution
    
    def get_video_info(self, video_path):
        """Get basic information about a video file"""
        try:
            cap = cv2.VideoCapture(video_path)
            if not cap.isOpened():
                logger.error(f"Could not open video file: {video_path}")
                return None
            
            info = {
                'frame_count': int(cap.get(cv2.CAP_PROP_FRAME_COUNT)),
                'fps': cap.get(cv2.CAP_PROP_FPS),
                'width': int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                'height': int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)),
                'codec': int(cap.get(cv2.CAP_PROP_FOURCC))
            }
            
            cap.release()
            logger.debug(f"Video info for {video_path}: {info}")
            return info
        except Exception as e:
            logger.error(f"Error getting video info for {video_path}: {e}")
            return None
    
    def embed_watermark_in_video(self, input_path, output_path, watermark_text, 
                                strength, watermarker, progress_callback: Optional[Callable] = None):
        """
        Embed watermark in a video file, keeping its audio
        
        Args:
            input_path: Path to input video
            output_path: Path to output video
            watermark_text: Text to embed as watermark
            strength: Watermark embedding strength
            watermarker: DCTWatermark instance
            progress_callback: Function to call with progress updates
            
        Returns:
            True if successful, False otherwise
        """
        # OpenCV reads and writes only the pictures: they go to a file of their
        # own, and the audio of the input is added at the end.
        base, extension = os.path.splitext(output_path)
        silent_path = f"{base}.silent{extension}"
        
        try:
            # Open input video
            cap = cv2.VideoCapture(input_path)
            if not cap.isOpened():
                return False
            
            # Get video properties
            fps = cap.get(cv2.CAP_PROP_FPS)
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            
            if total_frames == 0:
                cap.release()
                return False
            
            # Define codec and create VideoWriter
            fourcc = cv2.VideoWriter_fourcc(*'mp4v')
            out = cv2.VideoWriter(silent_path, fourcc, fps, (width, height))
            
            if not out.isOpened():
                cap.release()
                return False
            
            frame_count = 0
            written = 0
            previous = None
            
            while True:
                ret, frame = cap.read()
                if not ret:
                    break
                
                frame_count += 1
                
                # OpenCV writes a constant frame rate. Phones and screen recorders
                # do not: hold the last picture until the time of this one, or the
                # video would be shorter than its audio. One frame is within the
                # precision of the timestamps.
                pause = round(cap.get(cv2.CAP_PROP_POS_MSEC) * fps / 1000) - written
                if previous is not None and 1 < pause <= MAX_PAUSE_SECONDS * fps:
                    for _ in range(pause):
                        out.write(previous)
                    written += pause
                
                # Embed watermark in frame
                try:
                    previous = watermarker.embed_watermark(frame, watermark_text, strength)
                except Exception as e:
                    logger.warning(f"Error processing frame {frame_count}: {e}")
                    # Write original frame if watermarking fails
                    previous = frame
                out.write(previous)
                written += 1
                
                # Update progress
                if progress_callback:
                    progress_callback(frame_count, total_frames, "Processing")
            
            # Release resources
            cap.release()
            out.release()
            
            if has_audio(input_path):
                add_audio(silent_path, input_path, output_path)
            else:
                os.replace(silent_path, output_path)
            
            # Verify output file was created and has content
            if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                logger.info(f"Video processing completed successfully: {output_path}")
                return True
            else:
                logger.error(f"Output video file is empty or missing: {output_path}")
                return False
                
        except Exception as e:
            logger.error(f"Error processing video {input_path}: {e}", exc_info=True)
            return False
        finally:
            if os.path.exists(silent_path):
                os.remove(silent_path)
    
    def extract_watermark_from_video(self, video_path, watermark_length, watermarker, 
                                   frame_sample_rate=30):
        """
        Extract watermark from a video file by sampling frames
        
        Every frame carries the same bits, so the sampled frames are summed bit by
        bit: a frame that the codec damaged does not spoil the whole text.
        
        Args:
            video_path: Path to watermarked video
            watermark_length: Expected length of watermark text
            watermarker: DCTWatermark instance
            frame_sample_rate: Sample every Nth frame
            
        Returns:
            Most likely watermark text, or None if no frame could be read
        """
        try:
            cap = cv2.VideoCapture(video_path)
            if not cap.isOpened():
                return None
            
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            frame_count = 0
            coefficients = None
            sampled_frames = 0
            
            while True:
                ret, frame = cap.read()
                if not ret:
                    break
                
                # Sample frames at specified rate
                if frame_count % frame_sample_rate == 0:
                    try:
                        frame_coefficients = watermarker.read_coefficients(frame, watermark_length)
                        coefficients = (frame_coefficients if coefficients is None
                                        else coefficients + frame_coefficients)
                        sampled_frames += 1
                    except Exception as e:
                        print(f"Error extracting from frame {frame_count}: {e}")
                
                frame_count += 1
                
                # Don't need to process all frames for extraction
                if sampled_frames >= 10:
                    break
            
            cap.release()
            
            if coefficients is None:
                return None
            return watermarker.coefficients_to_text(coefficients)
                
        except Exception as e:
            print(f"Error extracting watermark from video: {e}")
            return None
    
    def validate_video_file(self, file_path):
        """
        Validate that a file is a readable video
        
        Args:
            file_path: Path to video file
            
        Returns:
            True if valid video, False otherwise
        """
        try:
            cap = cv2.VideoCapture(file_path)
            if not cap.isOpened():
                return False
            
            # Try to read the first frame
            ret, frame = cap.read()
            cap.release()
            
            return ret and frame is not None
            
        except Exception:
            return False
    
    def get_video_duration(self, video_path):
        """Get video duration in seconds"""
        try:
            cap = cv2.VideoCapture(video_path)
            if not cap.isOpened():
                return 0
            
            fps = cap.get(cv2.CAP_PROP_FPS)
            frame_count = cap.get(cv2.CAP_PROP_FRAME_COUNT)
            cap.release()
            
            return frame_count / fps if fps > 0 else 0
            
        except Exception:
            return 0
    
    def validate_video_comprehensive(self, file_path: str) -> Dict[str, Any]:
        """
        Comprehensive video validation with detailed report
        
        Args:
            file_path: Path to video file
            
        Returns:
            Dict with validation results and details
        """
        validation_result = {
            'valid': False,
            'file_exists': False,
            'file_size': 0,
            'readable': False,
            'has_video_stream': False,
            'has_audio_stream': False,
            'duration': 0,
            'frame_count': 0,
            'fps': 0,
            'resolution': (0, 0),
            'codec': None,
            'format': None,
            'errors': [],
            'warnings': []
        }
        
        try:
            # Check file existence and size
            file_path_obj = Path(file_path)
            if not file_path_obj.exists():
                validation_result['errors'].append('File does not exist')
                return validation_result
            
            validation_result['file_exists'] = True
            validation_result['file_size'] = file_path_obj.stat().st_size
            
            if validation_result['file_size'] == 0:
                validation_result['errors'].append('File is empty')
                return validation_result
            
            # Try to open with OpenCV
            cap = cv2.VideoCapture(file_path)
            if not cap.isOpened():
                validation_result['errors'].append('Cannot open video with OpenCV')
                cap.release()
                return validation_result
            
            validation_result['readable'] = True
            
            # Get video properties
            frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            fps = cap.get(cv2.CAP_PROP_FPS)
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            fourcc = int(cap.get(cv2.CAP_PROP_FOURCC))
            
            validation_result['frame_count'] = frame_count
            validation_result['fps'] = fps
            validation_result['resolution'] = (width, height)
            validation_result['codec'] = fourcc
            
            # Calculate duration
            if fps > 0:
                validation_result['duration'] = frame_count / fps
            
            # Check if we can read frames
            ret, frame = cap.read()
            if ret and frame is not None:
                validation_result['has_video_stream'] = True
            else:
                validation_result['errors'].append('Cannot read video frames')
            
            validation_result['has_audio_stream'] = has_audio(file_path)
            
            # Validate resolution
            if width < self.min_resolution[0] or height < self.min_resolution[1]:
                validation_result['warnings'].append(f'Resolution {width}x{height} is below minimum {self.min_resolution}')
            
            if width > self.max_resolution[0] or height > self.max_resolution[1]:
                validation_result['warnings'].append(f'Resolution {width}x{height} exceeds maximum {self.max_resolution}')
            
            # Validate frame rate
            if fps < 1 or fps > 120:
                validation_result['warnings'].append(f'Unusual frame rate: {fps} FPS')
            
            # Validate duration
            if validation_result['duration'] < 0.1:
                validation_result['warnings'].append('Video duration is very short')
            elif validation_result['duration'] > 7200:  # 2 hours
                validation_result['warnings'].append('Video duration is very long')
            
            cap.release()
            
            # Overall validation status
            validation_result['valid'] = (
                validation_result['readable'] and 
                validation_result['has_video_stream'] and 
                len(validation_result['errors']) == 0
            )
            
        except Exception as e:
            validation_result['errors'].append(f'Validation error: {str(e)}')
            logger.error(f"Comprehensive validation failed for {file_path}: {e}")
        
        return validation_result
    
    def estimate_processing_time(self, video_path: str, watermark_text: str) -> Dict[str, float]:
        """
        Estimate processing time for watermarking a video
        
        Args:
            video_path: Path to video file
            watermark_text: Watermark text to embed
            
        Returns:
            Dict with time estimates
        """
        try:
            info = self.get_video_info(video_path)
            if not info:
                return {'estimated_seconds': 0, 'confidence': 0}
            
            # Base processing rate (frames per second on average hardware)
            base_fps_rate = 30
            
            # Factors that affect processing speed
            resolution_factor = (info['width'] * info['height']) / (1920 * 1080)  # 1080p baseline
            watermark_factor = len(watermark_text) / 20  # 20 char baseline
            
            # Adjusted processing rate
            adjusted_rate = base_fps_rate / (resolution_factor * watermark_factor)
            
            # Estimated time
            estimated_seconds = info['frame_count'] / max(adjusted_rate, 1)
            
            return {
                'estimated_seconds': round(estimated_seconds, 1),
                'estimated_minutes': round(estimated_seconds / 60, 1),
                'confidence': 0.7,  # Moderate confidence in estimates
                'factors': {
                    'resolution_factor': round(resolution_factor, 2),
                    'watermark_factor': round(watermark_factor, 2),
                    'adjusted_rate': round(adjusted_rate, 1)
                }
            }
            
        except Exception as e:
            logger.error(f"Error estimating processing time: {e}")
            return {'estimated_seconds': 0, 'confidence': 0}
    
    def get_optimal_codec(self, input_path: str) -> str:
        """
        Determine optimal codec for output video based on input
        
        Args:
            input_path: Path to input video
            
        Returns:
            Optimal codec identifier
        """
        try:
            info = self.get_video_info(input_path)
            if not info:
                return 'mp4v'  # Default fallback
            
            width, height = info['width'], info['height']
            
            # Choose codec based on resolution and quality needs
            if width >= 1920 and height >= 1080:  # HD+
                return 'X264'  # Better quality for high resolution
            elif width >= 1280 and height >= 720:  # HD
                return 'mp4v'  # Good balance
            else:  # SD
                return 'XVID'  # Efficient for lower resolutions
                
        except Exception:
            return 'mp4v'  # Safe default
    
    def create_processing_stats(self) -> Dict[str, Any]:
        """
        Create processing statistics for monitoring
        
        Returns:
            Dict with current processing statistics
        """
        return {
            'timestamp': time.time(),
            'opencv_version': cv2.__version__,
            'available_codecs': self.supported_codecs,
            'max_resolution': self.max_resolution,
            'min_resolution': self.min_resolution
        }
