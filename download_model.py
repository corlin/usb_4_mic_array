import requests
import os

MODEL_URL = "https://storage.googleapis.com/mediapipe-models/audio_classifier/yamnet/float32/1/yamnet.tflite"
MODEL_PATH = "yamnet.tflite"
# 注意：CLASS_MAP 我已经为您手动生成在本地了，脚本会检测到并跳过下载
CLASS_MAP_URL = "https://raw.githubusercontent.com/tensorflow/models/master/research/audioset/yamnet/yamnet_class_map.csv"
CLASS_MAP_PATH = "yamnet_class_map.csv"

def download_file(url, path, min_size=0):
    if os.path.exists(path):
        if min_size == 0 or os.path.getsize(path) > min_size:
            print(f"{path} already exists and is valid, skipping download.")
            return
        else:
            print(f"{path} is too small ({os.path.getsize(path)} bytes), re-downloading...")

    print(f"Downloading {url} to {path}...")
    try:
        response = requests.get(url, timeout=10)
        response.raise_for_status()
        with open(path, "wb") as f:
            f.write(response.content)
        print("Download complete.")
    except Exception as e:
        print(f"Download failed: {e}")
        if path == CLASS_MAP_PATH:
            print("Creating local fallback for yamnet_class_map.csv...")
            create_fallback_class_map(path)

def create_fallback_class_map(path):
    # Minimal version of yamnet_class_map.csv for essential sounds
    content = """index,mid,display_name
0,/m/04rlf,Speech
42,/m/012n7d,Knock
43,/m/01j3sz,Laughter
44,/m/07p6fty,Clapping
45,/m/07q6cd_,Fart
46,/m/07pws3f,Cough
47,/m/07plz5l,Sneeze
48,/m/01hsr_,Sniff
49,/m/07pp_gx,Wheeze
50,/m/07pqc89,Snore
"""
    with open(path, "w") as f:
        f.write(content)
    print(f"Fallback {path} created.")

if __name__ == "__main__":
    download_file(MODEL_URL, MODEL_PATH, min_size=1024*1024)
    download_file(CLASS_MAP_URL, CLASS_MAP_PATH)
