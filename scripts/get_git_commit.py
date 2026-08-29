import subprocess
import os
from datetime import datetime

revision = ""

env_rev = os.environ.get("GIT_REV")
if not env_rev is None and env_rev != "":
    revision = env_rev
else:
    try:
        revision = (
            subprocess.check_output(["git", "rev-parse", "--short", "HEAD"])
            .strip()
            .decode("utf-8")
        )
    except Exception:
        revision = "NOT_GIT"

output = f"-DGIT_REV='\"{revision}\"'"

fwVersion = os.environ.get("FIRMWARE_VERSION")
if fwVersion is not None and fwVersion != "":
    output += f" -DFIRMWARE_VERSION='\"{fwVersion}\"'"
else:
    # 版本号 = 构建时的时间戳（本地时间，格式 YYYYMMDDHHMMSS）
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    output += f" -DFIRMWARE_VERSION='\"{timestamp}\"'"

print(output)
