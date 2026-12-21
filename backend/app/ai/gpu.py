"""GPU 직렬화 lock — 프로세스 전체에서 모델 forward를 하나씩만 돌린다.

평가 워커(이미지 forward), 검색·재채점(텍스트 forward), 태거 초기화가 같은 GPU 모델을
공유한다. 6GB 노트북 GPU에서 동시에 forward하면 PyTorch 내부 상태가 깨지거나 VRAM이
모자랄 수 있고, HF fast tokenizer는 동시 호출 시 "Already borrowed" 오류를 낼 수 있다.

RLock: lock을 쥔 코드가 다시 lock을 쓰는 함수를 불러도(예: 태거 초기화 → 텍스트 임베딩)
교착되지 않게.
"""

from __future__ import annotations

import threading

GPU_LOCK = threading.RLock()
