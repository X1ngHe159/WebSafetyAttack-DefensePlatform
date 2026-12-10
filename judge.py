"""课堂比赛的计分规则。consec_err_n 包含本次错误。"""


def decide(flag_match: bool, already_scored: bool, consec_err_n: int,
           already_penalized: bool) -> str:
    if flag_match:
        return "DUP_NO_SCORE" if already_scored else "SCORE_10"
    if consec_err_n == 3:
        return "ERR_WARN"
    if consec_err_n >= 4 and not already_penalized:
        return "ERR_PENALTY_50"
    return "ERR_NO_PENALTY"


RESULTS = {
    "SCORE_10": ("success", "提交正确，获得 10 分"),
    "DUP_NO_SCORE": ("info", "已提交过该 Flag，不重复计分"),
    "ERR_NO_PENALTY": ("danger", "Flag 不存在或不属于进行中实例"),
    "ERR_WARN": ("warning", "连续错误提交过多，继续错误提交将扣 50 分"),
    "ERR_PENALTY_50": ("danger", "已扣 50 分，请谨慎提交"),
    "CLOSED": ("warning", "实例已关闭，本次提交不计分"),
}
