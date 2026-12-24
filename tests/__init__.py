"""測試不碰硬體：這台主機接著 Arduino 時，也當作沒有前端放大模組。"""

from bladerf_monitor import frontend

REAL_LIST_BOARDS = frontend.list_boards     # 給 test_frontend 測試搜尋本身
frontend.list_boards = lambda: []
