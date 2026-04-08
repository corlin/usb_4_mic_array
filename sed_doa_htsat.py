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

# 导入 HTS-AT 和 PANNs 封装
from htsat_wrapper import HTSAT_Inference
from panns_wrapper import PANNs_Inference

# --- 配置参数 ---
CHANNELS = 1             # 默认使用单声道固件
SAMPLE_RATE = 32000      # HTS-AT 要求 32kHz
WINDOW_SECONDS = 10      # 滚动窗口长度
CHUNK_SIZE = 3200        # 100ms
INFERENCE_INTERVAL = 0.5 # 推理频率

# 识别阈值
PROB_THRESHOLD = 0.6     # 全局提高到 0.6
# 针对易误报类别的特殊高阈值
CLASS_SPECIFIC_THRESHOLDS = {
    "Music": 0.75,
    "Animal": 0.70,
    "Speech": 0.65,
    "Cough": 0.70
}
BUFFER_SIZE = SAMPLE_RATE * WINDOW_SECONDS

class HTSAT_DOA_Service:
    def __init__(self):
        print("* 初始化 HTS-AT + PANNs 识别服务...")
        
        # 模型路径 (核对文件名)
        self.htsat_model_path = "/Users/corlin/2026/usb_4_mic_array/model/HTSAT_AudioSet_Saved_1.ckpt"
        self.panns_model_path = "/Users/corlin/2026/usb_4_mic_array/model/Cnn14_mAP=0.431.pth"
        
        # 初始化双模型
        self.htsat = HTSAT_Inference(self.htsat_model_path)
        self.panns = PANNs_Inference(self.panns_model_path)
        
        # 2. 修复硬件初始化 (ReSpeaker 4-Mic Array)
        try:
            from tuning import Tuning
            dev = usb.core.find(idVendor=0x2886, idProduct=0x0018)
            if dev:
                self.tuning = Tuning(dev)
                print("* 已连接 ReSpeaker 硬件 (DOA 就绪)")
            else:
                print("! 未发现 ReSpeaker 硬件，请检查连接")
                self.tuning = None
        except Exception as e:
            print(f"! 驱动初始化失败: {e}. DOA 将回退为 0°")
            self.tuning = None

        # 3. 运行状态
        self.audio_buffer = collections.deque(maxlen=BUFFER_SIZE)
        self.running = True
        self.p = pyaudio.PyAudio()
        self.stream = None
        
        # 结果平滑缓存 (直接每帧处理即可)
        self.history_probs = collections.deque(maxlen=3)

    def _audio_highpass_filter(self, data, cutoff=200, fs=32000, order=5):
        """简单的数字高通滤波，消除环境低频底噪"""
        nyq = 0.5 * fs
        normal_cutoff = cutoff / nyq
        b, a = butter(order, normal_cutoff, btype='high', analog=False)
        return lfilter(b, a, data)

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
            print(f"* 音频流已开启 (32000Hz, DeviceIdx: {device_index})")
            
            while self.running:
                try:
                    raw_data = self.stream.read(CHUNK_SIZE, exception_on_overflow=False)
                    samples = np.frombuffer(raw_data, dtype=np.float32)
                    
                    # 线程安全地填入缓冲区
                    self.audio_buffer.extend(samples)
                except Exception as e:
                    print(f"! 采集错误: {e}")
                    time.sleep(0.1)
        except Exception as e:
            print(f"! 无法打开音频设备: {e}")
            self.running = False

    def _find_respeaker_index(self):
        for i in range(self.p.get_device_count()):
            dev = self.p.get_device_info_by_index(i)
            if "ReSpeaker" in dev['name']:
                return i
        return None

    def get_doa(self):
        if self.tuning:
            try:
                return self.tuning.direction
            except:
                pass
        return 0

    def run_inference(self):
        """推理线程：每隔 INFERENCE_INTERVAL 执行一次模型预测"""
        print("* 推理引擎启动...")
        
        last_buffering_print = 0
        while self.running:
            start_time = time.time()
            
            # 获取当前缓冲区长度
            current_len = len(self.audio_buffer)
            
            # 1. 启动前的缓冲进度展示
            if current_len < BUFFER_SIZE:
                progress = (current_len / BUFFER_SIZE) * 100
                if time.time() - last_buffering_print > 1.0: # 每秒打印一次进度
                    print(f"\r* 正在缓冲音频: {progress:.1f}% ({current_len}/{BUFFER_SIZE})", end="", flush=True)
                    last_buffering_print = time.time()
                time.sleep(0.1)
                continue
            
            # 转换为 numpy 数组
            audio_data = np.array(list(self.audio_buffer))
            
            # 2. 物理能量检查 (提高调试透明度)
            rms = np.sqrt(np.mean(audio_data**2))
            if rms < 0.01: # 如果能量极低
                if time.time() - last_buffering_print > 2.0:
                    print(f"\r[静音中] RMS: {rms:.4f} (门限: 0.02)", end="", flush=True)
                    last_buffering_print = time.time()
                time.sleep(INFERENCE_INTERVAL)
                continue

            # 3. 正式执行模型推理
            try:
                inf_start = time.time()
                
                # 执行 HTS-AT 推理
                hts_probs = self.htsat.predict(audio_data)
                # 执行 PANNs 推理
                panns_probs = self.panns.predict(audio_data)
                
                delta_ms = int((time.time() - inf_start) * 1000)
                
                # 3. 分别处理结果 (不再平均)
                def get_top_valid(probs, model_wrapper):
                    idx = np.argmax(probs)
                    prob = probs[idx]
                    label = model_wrapper.get_label_name(idx)
                    required_prob = CLASS_SPECIFIC_THRESHOLDS.get(label, PROB_THRESHOLD)
                    if prob > required_prob:
                        if label in ["Stomach rumble", "Inside, small room", "Snort"]:
                            return None
                        return (label, prob)
                    return None

                res_hts = get_top_valid(hts_probs, self.htsat)
                res_pan = get_top_valid(panns_probs, self.panns)
                
                # 4. 获取实时方向
                current_doa = self.get_doa()
                
                # 5. 同时打印两个模型的结果 (Side-by-Side)
                if res_hts or res_pan:
                    timestamp = time.strftime("%H:%M:%S")
                    hts_str = f"HTS: {res_hts[0]:15} ({res_hts[1]:.2f})" if res_hts else "HTS: None"
                    pan_str = f"PAN: {res_pan[0]:15} ({res_pan[1]:.2f})" if res_pan else "PAN: None"
                    print(f"[{timestamp}] [Δ {delta_ms:3d}ms] DOA: {current_doa:3d}° | {hts_str} | {pan_str}")
                
            except Exception as e:
                # 打印异常以便调试
                # print(f"! 推理异常: {e}")
                pass
            
            # 控制预测频率
            elapsed = time.time() - start_time
            sleep_time = max(0, INFERENCE_INTERVAL - elapsed)
            time.sleep(sleep_time)
            
    def start(self):
        self.t_audio = threading.Thread(target=self.capture_audio, daemon=True)
        self.t_inf = threading.Thread(target=self.run_inference, daemon=True)
        
        self.t_audio.start()
        self.t_inf.start()
        
        print("\n* 系统运行中。按 Ctrl+C 停止。")
        try:
            while self.running:
                time.sleep(1)
        except KeyboardInterrupt:
            print("\n* 正在停止...")
            self.running = False
            if self.stream:
                self.stream.stop_stream()
                self.stream.close()
            self.p.terminate()

if __name__ == "__main__":
    service = HTSAT_DOA_Service()
    service.start()
