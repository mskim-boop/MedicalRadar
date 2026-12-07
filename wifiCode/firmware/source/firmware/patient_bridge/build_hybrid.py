"""Build the generic ESP32 application. Site data is commissioned separately."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/"combined"))
from reflection_live import ReflectionGrid

def build(work, *, stage_only=False):
    source=Path(__file__).resolve().parent
    target=work/"src"
    target.mkdir(parents=True,exist_ok=True)
    for name in ("main.cpp","bed_fall.cpp","bed_fall.h","below_floor.inc","hybrid_storage.h","boot_reflection.h","hybrid.cpp","hybrid.h",
                 "scene_window.c","scene_window.h","empty_power_fall.c","empty_power_fall.h","wifi_raw.cpp","wifi_raw.h","wifi_route.h"):
        shutil.copy2(source/name,target/name)
    shutil.copy2(ROOT/"firmware/patient_source/patient_core.h",target/"patient_core.h")
    grid=ReflectionGrid(dict(x=0,y=0,z=0,yaw=0,pitch=0,roll=0))
    with (target/"hybrid_steering.h").open("w",encoding="ascii") as f:
        f.write(f"#pragma once\n#define HYBRID_DIRECTIONS {grid.shape[1]}\nstatic const float hybrid_steering[]={{\n")
        for row in grid.steering.view("f4"):
            f.write(",".join(f"{float(v):.9e}f" for v in row)+",\n")
        f.write("};\n")
    cfg=(ROOT/"combined/profile_tracking.cfg").read_text(encoding="utf-8")
    lines=[s.strip() for s in cfg.splitlines() if s.strip() and not s.lstrip().startswith("%")]
    (target/"sensor_profile.h").write_text("static const char *SENSOR_PROFILE[]={\n"+
        ",\n".join(map(json.dumps,lines))+"};\n#define SENSOR_PROFILE_COUNT (sizeof(SENSOR_PROFILE)/sizeof(SENSOR_PROFILE[0]))\n")
    (work/"platformio.ini").write_text("[env:esp32]\nplatform = espressif32@7.0.1\nboard = esp32dev\nframework = arduino\nboard_build.partitions = com6_partitions.csv\nbuild_flags = -DHRS_HYBRID -DHRS_COMPACT_FLOOR_WEIGHTS -DCORE_DEBUG_LEVEL=0 -DHRS_WIFI_RAW -DHRS_WIFI_QUEUE_LENGTH=3\n")
    (work/"com6_partitions.csv").write_text(
        "nvs,data,nvs,0x9000,0x5000,\n"
        "otadata,data,ota,0xe000,0x2000,\n"
        "app0,app,ota_0,0x10000,0x1e0000,\n"
        "app1,app,ota_1,0x1f0000,0x1e0000,\n"
        "spiffs,data,spiffs,0x3d0000,0x30000,\n", encoding="ascii")
    if stage_only:
        return
    subprocess.run([sys.executable,"-m","platformio","run","--project-dir",str(work)],check=True)
    image=work/".pio/build/esp32/firmware.bin"
    print(image,hashlib.sha256(image.read_bytes()).hexdigest())
if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("work",type=Path)
    p.add_argument("--stage-only", action="store_true")
    args = p.parse_args()
    build(args.work.resolve(), stage_only=args.stage_only)
