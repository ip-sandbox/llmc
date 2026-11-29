# 架空の手引き
- workers は 8 を超えると切り替えの負荷で遅くなる
- queue は workers × batch × 2 以上が必要
