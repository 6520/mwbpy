"""脱离包路径时的便捷启动脚本：python run.py --config config.json"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mwbpy.__main__ import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
