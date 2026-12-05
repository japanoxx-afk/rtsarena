import os

# 시험 중에는 설치 프로그램 사본(arena/mirror.py)이 GitHub 에 나가지 않게 끈다 (시험은 가짜 받기로 따로).
os.environ["ARENA_MIRROR"] = "0"
