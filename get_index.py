import pyaudio

p = pyaudio.PyAudio()
info = p.get_host_api_info_by_index(0)
numdevices = info.get('deviceCount')

print("Searching for Input Devices...")
for i in range(0, numdevices):
    if (p.get_device_info_by_host_api_device_index(0, i).get('maxInputChannels')) > 0:
        print("Input Device id ", i, " - ", p.get_device_info_by_host_api_device_index(0, i).get('name'))

print("\nPlease find 'ReSpeaker 4 Mic Array (UAC1.0)' in the list and note its Device id.")
print("Then update RESPEAKER_INDEX in record.py to use the correct Device id.")
