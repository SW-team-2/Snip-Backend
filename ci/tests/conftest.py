import sys
from pathlib import Path

# ci/ 의 스크립트를 모듈로 불러온다 (패키지가 아니라 단독 실행 스크립트이므로)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
