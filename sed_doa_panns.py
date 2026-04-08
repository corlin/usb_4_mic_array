import time
import threading
import collections
import numpy as np
import pyaudio
import usb.core
import usb.util
import torch
from scipy.signal import butter, lfilter
from usb_pixel_ring_v2 import PixelRing
from panns_wrapper import PANNs_Inference

# --- 配置参数 ---
CHANNELS = 1             # 使用单声道固件
SAMPLE_RATE = 32000      # PANNs 训练采样率
WINDOW_SECONDS = 5       # 缩短到 5 秒，启动更快
CHUNK_SIZE = 3200        # 100ms 步进
INFERENCE_INTERVAL = 0.5 # 推理频率
BUFFER_SIZE = SAMPLE_RATE * WINDOW_SECONDS

# 识别阈值
PROB_THRESHOLD = 0.55     # PANNs 比较敏感，略微降低一点点默认阈值
CLASS_SPECIFIC_THRESHOLDS = {
    "Music": 0.70,
    "Animal": 0.70,
    "Speech": 0.55,
    "Cough": 0.65,
    "Burping, eructation": 0.75
}

class PANNS_DOA_Service:
    def __init__(self):
        print("* 初始化 PANNs (Cnn14) 专项识别服务...")
        
        # 权重路径
        self.model_path = "/Users/corlin/2026/usb_4_mic_array/model/Cnn14_mAP=0.431.pth"
        
        # 初始化 PANNs 推理引擎
        self.panns = PANNs_Inference(self.model_path)
        
        # 硬件初始化 (ReSpeaker 4-Mic Array)
        try:
            from tuning import Tuning
            import usb.core
            dev = usb.core.find(idVendor=0x2886, idProduct=0x0018)
            if dev:
                self.tuning = Tuning(dev)
                print("* 已连接 ReSpeaker 硬件 (DOA 就绪)")
            else:
                self.tuning = None
                print("! 未发现 ReSpeaker 硬件")
        except Exception as e:
            print(f"! 驱动初始化失败: {e}")
            self.tuning = None

        self.audio_buffer = collections.deque(maxlen=BUFFER_SIZE)
        self.running = True
        self.capture_active = False # 健康检查位
        self.p = pyaudio.PyAudio()
        self.stream = None

    def capture_audio(self):
        """音频采集线程"""
        device_index = self._find_respeaker_index()
        try:
            self.stream = self.p.open(
                format=pyaudio.paFloat32,
                channels=CHANNELS,
                rate=SAMPLE_RATE,
                input=True,
                input_device_index=device_index,
                frames_per_buffer=CHUNK_SIZE
            )
            print(f"* 音频流已开启 (DeviceIdx: {device_index})")
            self.capture_active = True
            
            while self.running:
                try:
                    raw_data = self.stream.read(CHUNK_SIZE, exception_on_overflow=False)
                    if not raw_data:
                        continue
                    samples = np.frombuffer(raw_data, dtype=np.float32)
                    self.audio_buffer.extend(samples)
                except Exception as e:
                    print(f"\n! 读取音频异常: {e}")
                    break
        except Exception as e:
            print(f"! 无法打开音频设备: {e}")
        finally:
            self.capture_active = False
            self.running = False

    def _find_respeaker_index(self):
        for i in range(self.p.get_device_count()):
            try:
                dev = self.p.get_device_info_by_index(i)
                if "ReSpeaker" in dev['name']:
                    return i
            except: pass
        return None

    def get_doa(self):
        if self.tuning:
            try: return self.tuning.direction
            except: pass
        return 0

    def run_inference(self):
        """推理主循环"""
        print("* 推理引擎启动...")
        last_buff_print = 0
        
        while self.running:
            if not self.capture_active and len(self.audio_buffer) == 0:
                time.sleep(1)
                continue

            start_time = time.time()
            curr_len = len(self.audio_buffer)
            
            # 1. 缓冲检查 (5秒)
            if curr_len < BUFFER_SIZE:
                if time.time() - last_buff_print > 1.0:
                    pct = (curr_len/BUFFER_SIZE)*100
                    print(f"\r* 正在初始化音频缓冲: {pct:.1f}% ({curr_len}/{BUFFER_SIZE})", end="", flush=True)
                    last_buff_print = time.time()
                time.sleep(0.1)
                continue
            
            audio_data = np.array(list(self.audio_buffer))
            
            # 2. 能量门限
            rms = np.linalg.norm(audio_data) / np.sqrt(len(audio_data))
            if rms < 0.005: # 降低一点静音门限，防止漏报
                time.sleep(INFERENCE_INTERVAL)
                continue

            # 3. PANNs 预测
            try:
                inf_start = time.time()
                probs = self.panns.predict(audio_data)
                delta_ms = int((time.time() - inf_start) * 1000)
                
                # 寻找 Top 1
                idx = np.argmax(probs)
                prob = probs[idx]
                label = self.panns.get_label_name(idx)
                
                # 过滤逻辑
                required_prob = CLASS_SPECIFIC_THRESHOLDS.get(label, PROB_THRESHOLD)
                
                if prob > required_prob:
                    # 屏蔽一些无关紧要的环境背景音说明
                    if label in ["Inside, small room", "Silence"]:
                        continue
                        
                    current_doa = self.get_doa()
                    timestamp = time.strftime("%H:%M:%S")
                    bar = "●" * int(prob * 10)
                    print(f"[{timestamp}] [Δ {delta_ms:3d}ms] DOA: {current_doa:3d}° | {label:25} ({prob:.2f}) {bar}")
                
            except Exception as e:
                # print(f"! 推理异常: {e}")
                pass
            
            elapsed = time.time() - start_time
            time.sleep(max(0, INFERENCE_INTERVAL - elapsed))
            
            elapsed = time.time() - start_time
            time.sleep(max(0, INFERENCE_INTERVAL - elapsed))

    def start(self):
        threads = [
            threading.Thread(target=self.capture_audio, daemon=True),
            threading.Thread(target=self.run_inference, daemon=True)
        ]
        for t in threads: t.start()
        
        print("\n* PANNs 专项系统运行中。按 Ctrl+C 停止。")
        try:
            while self.running: time.sleep(1)
        except KeyboardInterrupt:
            print("\n* 正在安全停机...")
            self.running = False
            if self.stream: self.stream.close()
            self.p.terminate()

if __name__ == "__main__":
    service = PANNS_DOA_Service()
    service.start()
