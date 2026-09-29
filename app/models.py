"""DB 모델 접근 위치.

모델은 SW-team-2/2gether 레포가 관리한다.
external/2gether 서브모듈로 연결해 그 파일을 그대로 읽는다.
두 레포 모두 최상위 폴더가 `app` 이라 일반 import 로는 불러올 수 없어서 파일 경로로 불러온다.

모델이 이 레포로 옮겨지면 이 파일을 실제 모델 정의로 교체하면 된다.
"""

import importlib.util
import sys
from pathlib import Path

_MODELS_PATH = Path(__file__).resolve().parents[1] / "external" / "2gether" / "app" / "models.py"
_MODULE_NAME = "_2gether_models"

if not _MODELS_PATH.exists():
    raise ImportError(
        f"{_MODELS_PATH} 가 없습니다. 2gether 서브모듈을 받아 주세요: git submodule update --init"
    )

_spec = importlib.util.spec_from_file_location(_MODULE_NAME, _MODELS_PATH)
_module = importlib.util.module_from_spec(_spec)
sys.modules[_MODULE_NAME] = _module
_spec.loader.exec_module(_module)

Base = _module.Base
User = _module.User
Url = _module.Url
Click = _module.Click

__all__ = ["Base", "Click", "Url", "User"]
