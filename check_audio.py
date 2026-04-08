import pyaudio

def list_devices():
    p = pyaudio.PyAudio()
    print("\n 可用的音频设备列表:")
    print("-" * 50)
    for i in range(p.get_device_count()):
        dev = p.get_device_info_by_index(i)
        name = dev['name']
        sr = int(dev['defaultSampleRate'])
        ch = dev['maxInputChannels']
        if ch > 0:
            print(f"Index {i:2}: {name:30} | 采样率: {sr}Hz | 通道数: {ch}")
    print("-" * 50)
    p.terminate()

if __name__ == "__main__":
    list_devices()
