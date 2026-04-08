import os
import sys
import time
import threading
import collections
import csv
import numpy as np
import pyaudio
from datetime import datetime
from tuning import Tuning
import usb.core
try:
    import tflite_runtime.interpreter as tflite
except ImportError:
    try:
        from tensorflow import lite as tflite
    except ImportError:
        print("错误: 请确保已安装 tflite-runtime (uv add tflite-runtime)")
        sys.exit(1)

# --- 配置参数 ---
RESPEAKER_RATE = 16000
RESPEAKER_CHANNELS = 6  # 默认 6 通道
# 硬件配置
RESPEAKER_NAME = "ReSpeaker"
TARGET_RATE = 16000  # YAMNet 需要 16k
CHANNELS = 6
CHUNK = 1024  # 回复标准缓存大小
RECORD_SECONDS = 0.975

MODEL_PATH = "yamnet.tflite"
CLASS_MAP_PATH = "yamnet_class_map.csv"
ZH_MAP_PATH = "yamnet_class_map_zh.csv"

# 识别参数
CONFIDENCE_THRESHOLD = 0.35
HIGH_CONFIDENCE_THRESHOLD = 0.80  # 高置信度阈值标识

# 关注的声音分类
TARGET_CLASSES = [
    'Knock', 'Door', 'Speech', 'Singing', 'Music', 'Vocal music', 
    'Keyboard typing', 'Bell', 'Whistle', 'Shout', 'Scream'
]

# 中文标签映射路径
CLASS_MAP_ZH_PATH = "yamnet_class_map_zh.csv"

class SED_DOA_Service:
    def __init__(self, target_index=None, high_threshold=0.8):
        self.running = False
        self.target_index = target_index
        self.high_threshold = high_threshold
        
        # 缓冲区现在根据目标频率计算 (16000)
        # YAMNet 需要 15600 个样本，每块约 1024 个样本，所以设为 32 足够容纳约 2 秒的数据
        self.audio_buffer = collections.deque(maxlen=32)
        self.lock = threading.Lock()
        self.last_label = None
        self.last_time = 0
        self.current_rms = 0
        self.actual_capture_rate = TARGET_RATE
        
        # 结果平滑缓冲区：存入最近 5 次预测的分值向量
        self.scores_buffer = collections.deque(maxlen=5)
        
        # 易误报标签库
        self.noisy_hallucination_labels = ["Roar", "Rumble", "Hum", "Electro", "Static"]
        
        # 预定义高通滤波器 (200Hz) 以消除轰鸣声干扰
        from scipy import signal
        nyq = 0.5 * TARGET_RATE
        low_cutoff = 200.0 / nyq
        self.b_hp, self.a_hp = signal.butter(2, low_cutoff, btype='high')
        self.zi_hp = signal.lfilter_zi(self.b_hp, self.a_hp) * 0
        
        # 初始化硬件 DOA
        try:
            self.dev = usb.core.find(idVendor=0x2886, idProduct=0x0018)
            if not self.dev:
                print("Warning: ReSpeaker Mic Array not found. Using default audio device.")
            self.mic_tuning = Tuning(self.dev) if self.dev else None
        except Exception as e:
            print(f"Warning: USB HID error ({e}). DOA mapping might be disabled.")
            self.mic_tuning = None
        
        # 加载模型
        self.interpreter = tflite.Interpreter(model_path=MODEL_PATH)
        self.interpreter.allocate_tensors()
        self.input_details = self.interpreter.get_input_details()
        self.output_details = self.interpreter.get_output_details()
        
        # 1. 加载中文映射表
        self.zh_map = {}
        if os.path.exists(ZH_MAP_PATH):
            try:
                with open(ZH_MAP_PATH, 'r', encoding='utf-8') as f:
                    reader = csv.reader(f)
                    try:
                        next(reader) # 尝试跳过表头
                    except StopIteration:
                        pass
                    # 映射: display_name (英文) -> chinese_name (中文)，增加 strip 增强鲁棒性
                    for rows in reader:
                        if len(rows) >= 3:
                            self.zh_map[rows[1].strip()] = rows[2].strip()
                print(f"* Loaded {len(self.zh_map)} Chinese translations.")
            except Exception as e:
                print(f"! Error loading ZH map: {e}")
        elif os.path.exists(CLASS_MAP_ZH_PATH): # 兼容旧路径名
            try:
                with open(CLASS_MAP_ZH_PATH, 'r', encoding='utf-8') as f:
                    reader = csv.DictReader(f)
                    self.zh_map = {row['display_name']: row['chinese_name'] for row in reader}
                print(f"* Loaded {len(self.zh_map)} translations (legacy map).")
            except Exception as e:
                print(f"! Error loading legacy ZH map: {e}")
        
        # 2. 读取模型自带的标签映射
        self.class_names = []
        if os.path.exists(CLASS_MAP_PATH):
            try:
                with open(CLASS_MAP_PATH, 'r') as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        self.class_names.append(row['display_name'])
                print(f"* Loaded {len(self.class_names)} YAMNet labels.")
            except Exception as e:
                print(f"! Error loading class map labels: {e}")
        else:
            print("Error: Original Yamnet class map not found!")
            sys.exit(1)

    def capture_audio(self):
        from scipy import signal
        p = pyaudio.PyAudio()
        
        print("* Detecting audio devices...")
        candidates = []
        for i in range(p.get_device_count()):
            dev_info = p.get_device_info_by_index(i)
            if RESPEAKER_NAME.lower() in dev_info['name'].lower() and dev_info['maxInputChannels'] > 0:
                candidates.append((i, dev_info))
                print(f"  [FOUND] Index {i}: {dev_info['name']} (Channels: {dev_info['maxInputChannels']})")
        
        target_idx = None
        current_channels = CHANNELS # 默认 6
        
        # 如果指定了 Index，直接使用
        if self.target_index is not None:
            target_idx = self.target_index
            dev_info = p.get_device_info_by_index(target_idx)
            current_channels = dev_info['maxInputChannels']
            print(f"* Using manually specified Index {target_idx} ({current_channels} channels)")
        else:
            # 自动探测逻辑
            if not candidates:
                print("! No ReSpeaker device found. Listing all available input devices:")
                for i in range(p.get_device_count()):
                    info = p.get_device_info_by_index(i)
                    if info['maxInputChannels'] > 0:
                        print(f"  Index {i}: {info['name']} (Channels: {info['maxInputChannels']})")
                self.running = False
                return
            
            # 优先选择 6 声道的 Index
            for idx, info in candidates:
                if info['maxInputChannels'] == 6:
                    target_idx = idx
                    current_channels = 6
                    print(f"* Auto-selected Index {idx} (6-channel optimized)")
                    break
            
            if target_idx is None:
                target_idx = candidates[0][0]
                current_channels = candidates[0][1]['maxInputChannels']
                print(f"* Selected Index {target_idx} (Channels: {current_channels})")
        
        # 2. 核心：获取硬件原生默认参数开启音频流
        device_info = p.get_device_info_by_index(target_idx)
        native_rate = int(device_info['defaultSampleRate'])
        native_channels = int(device_info['maxInputChannels'])
        
        print(f"* Hardware defaults: {native_rate}Hz, {native_channels}Ch")
        
        # 给系统长一点的释放时间
        time.sleep(1.0)
        
        stream = None
        try:
            stream = p.open(
                format=pyaudio.paInt16,
                channels=native_channels,
                rate=native_rate,
                input=True,
                input_device_index=target_idx,
                frames_per_buffer=CHUNK
            )
        except Exception as e:
            print(f"! Failed with Index {target_idx}, trying SYSTEM DEFAULT...")
            try:
                time.sleep(1.0)
                native_channels = 1
                stream = p.open(
                    format=pyaudio.paInt16,
                    channels=native_channels,
                    rate=native_rate,
                    input=True,
                    frames_per_buffer=CHUNK
                )
            except Exception as e2:
                print(f"! CRITICAL: All capture attempts failed: {e2}")
                self.running = False
                return

        self.actual_channels = native_channels
        self.actual_capture_rate = native_rate
        print(f"* Audio stream successfully opened ({native_rate}Hz, {self.actual_channels}Ch)")
        
        while self.running:
            try:
                data = stream.read(CHUNK, exception_on_overflow=False)
                # 根据实际打开的声道数转换数据
                audio_array = np.frombuffer(data, dtype=np.int16)
                if self.actual_channels > 1:
                    audio_array = audio_array.reshape(-1, self.actual_channels)
                    raw_audio = audio_array[:, 0].astype(np.float32) / 32768.0
                else:
                    raw_audio = audio_array.astype(np.float32) / 32768.0
                
                # 信号预处理：去直流偏移
                raw_audio = raw_audio - np.mean(raw_audio)
                
                step = self.actual_capture_rate / TARGET_RATE
                if step <= 1.0:
                    resampled_audio = raw_audio
                else:
                    # 使用 scipy.signal.decimate 进行抗混叠高质量降采样
                    decimation_factor = int(step)
                    try:
                        resampled_audio = signal.decimate(raw_audio, decimation_factor, ftype='fir')
                    except Exception:
                        # 回退到简单抽样（如果 decimate 失败）
                        resampled_audio = raw_audio[::decimation_factor]
                
                # 应用高通滤波 (150Hz+) 消除低频底噪
                from scipy import signal
                resampled_audio, self.zi_hp = signal.lfilter(self.b_hp, self.a_hp, resampled_audio, zi=self.zi_hp)
                
                self.current_rms = np.sqrt(np.mean(resampled_audio**2))
                
                # 噪声门控：提升至 0.01。如果音量微弱，认为环境静默
                if self.current_rms < 0.01:
                    resampled_audio = np.zeros_like(resampled_audio)
                
                with self.lock:
                    self.audio_buffer.append(resampled_audio)
            except Exception as e:
                print(f"! Audio capture error: {e}")
                break
        
        if stream:
            stream.stop_stream()
            stream.close()
        p.terminate()

    def run_inference(self):
        print("* Starting Inference Engine...")
        while self.running:
            # 只有当缓冲区填满一个完整的预测窗口时才进行推理
            if len(self.audio_buffer) < self.audio_buffer.maxlen:
                time.sleep(0.1)
                continue

            with self.lock:
                # 合并缓冲区中的所有 float32 片段
                inference_data = np.concatenate(list(self.audio_buffer))
            
            # YAMNet 需要 15600 样本 (0.975s @ 16kHz)
            if len(inference_data) > 15600:
                inference_data = inference_data[:15600]
            elif len(inference_data) < 15600:
                inference_data = np.pad(inference_data, (0, 15600 - len(inference_data)))
            
            # 推理
            # 强制转换为 FLOAT32 解决 TFLite 报错
            inference_data = inference_data.astype(np.float32)
            
            self.interpreter.set_tensor(self.input_details[0]['index'], inference_data)
            self.interpreter.invoke()
            raw_scores = self.interpreter.get_tensor(self.output_details[0]['index'])[0]
            
            # --- 专业优化：时间平滑 (Temporal Smoothing) ---
            self.scores_buffer.append(raw_scores)
            # 取最近 5 帧的平均值
            scores = np.mean(list(self.scores_buffer), axis=0)
            
            # 找到平均分值最高分类
            top_index = np.argmax(scores)
            confidence = scores[top_index]
            label = self.class_names[top_index] if top_index < len(self.class_names) else "Unknown"
            
            # --- 专业优化：标签冲突解决与重排 (Label Re-ranking) ---
            # 获取前 5 个候选标签
            top_5_indices = np.argsort(scores)[-5:][::-1]
            top_5_labels = [self.class_names[i] for i in top_5_indices]
            
            # 如果第一名是“咆哮/轰鸣”，但前五里有“音乐/人声/唱歌”，进行修正
            if label in ["Roar", "Rumble", "Thunder"] and self.current_rms > 0.02:
                for idx in top_5_indices:
                    candidate = self.class_names[idx]
                    # 如果候选者中有我们关注的目标分类（如音乐、语音）
                    if any(t.lower() in candidate.lower() for t in TARGET_CLASSES):
                        label = candidate
                        confidence = scores[idx]
                        break
            
            # --- 专业优化：底噪拦截 (Hallucination Suppression) ---
            no_info_labels = ["Silence", "Unknown", "Background noise"]
            is_noise_hallucination = any(nl.lower() in label.lower() for nl in self.noisy_hallucination_labels)
            
            # 如果音量极低 (< 0.05) 且识别为“疑似底噪”类标签，强制归为静默或降低置信度
            if self.current_rms < 0.05 and is_noise_hallucination:
                confidence = 0.0  # 拦截误报
                
            # 翻译为中文
            display_label = self.zh_map.get(label, label)
            
            # 高置信度判断
            is_high = confidence >= self.high_threshold
            # 过滤逻辑：有些标签（如咆哮）即使平滑后，置信度也可能虚高
            if is_noise_hallucination and confidence < 0.95: 
                is_high = False
                
            prefix = "[!!!] " if is_high else "      "
            suffix = " ★" if is_high else ""
            
            if confidence > CONFIDENCE_THRESHOLD:
                # 检查是否是我们需要关注的声音
                is_target = any(t.lower() in label.lower() for t in TARGET_CLASSES)
                
                if is_target or confidence > 0.6:
                    try:
                        current_time = time.time()
                        # 逻辑：平滑后的输出频率控制
                        if label != self.last_label or (current_time - self.last_time) > 2.0:
                            # 获取角度
                            doa_angle = self.mic_tuning.direction if self.mic_tuning else None
                            timestamp = datetime.now().strftime("%H:%M:%S")
                            
                            v_bar = "●" * int(self.current_rms * 50)
                            dir_str = f"方向: {doa_angle:3d}°" if doa_angle is not None else "方向: UNK"
                            
                            print(f"[{timestamp}] {prefix}{display_label:16s} ({confidence:0.2f}) [VOL: {self.current_rms:0.4f}] {v_bar} {suffix} {dir_str}")
                            
                            self.last_label = label
                            self.last_time = current_time
                    except Exception as e:
                        print(f"! Print error: {e}")
            
            # 适当休眠，降低推理频率，减少 CPU 占用
            time.sleep(0.3)

    def start(self):
        self.running = True
        self.t1 = threading.Thread(target=self.capture_audio)
        self.t2 = threading.Thread(target=self.run_inference)
        self.t1.start()
        self.t2.start()

    def stop(self):
        print("\n* Stopping...")
        self.running = False
        self.t1.join()
        self.t2.join()
        print("* Service Terminated.")

if __name__ == "__main__":
    service = SED_DOA_Service()
    service.start()
