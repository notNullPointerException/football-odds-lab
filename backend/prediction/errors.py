# -*- coding: utf-8 -*-
"""预测失败的异常类型。

为什么要跟 `predict_fixture` 的 `return None` 分开：

  return None          = 【不需要预测】：黑名单对阵、库里查无此场。属正常跳过
  raise PredictError   = 【该预测但没跑成】：特征不足 / 联赛没模型 / LLM 没回来

以前一律 `return None`，接口层只能笼统回一句「预测失败（数据不足或比赛不存在）」——
于是「LLM 超时」和「这个联赛根本没模型」在页面上一模一样，都得去翻日志才知道。
分开之后 API 能把原因原样带出去，页面上的失败格子也能写清楚是哪一步。

放在独立模块（不写进 predict.py）是为了让 `app/api/` 能直接 import 接住它：
predict.py 顶部要拖 pandas / xgboost / plotly 一堆重依赖，import 一次很贵。
"""


class PredictError(Exception):
    """单场预测失败。reason 给人看，stage 给日志和排查用。"""

    def __init__(self, reason: str, stage: str = ""):
        super().__init__(reason)
        self.reason = reason    # 一句话原因，会原样显示给用户
        self.stage = stage      # feature / model / llm


# ── 预测服务不可用时的用户话术 ──────────────────────────────
# 原则：只告诉用户「现在用不了、下一步怎么办」，不暴露 key / 余额 / HTTP 状态码
# 这类系统细节。用户搞不定，统一引导去联系客服；客服再转给开发者处理。
LLM_BUSY_REASON = "当前使用人数较多，请稍后再试；如长时间无法预测，请联系客服处理"
LLM_UNAVAILABLE_REASON = "AI 预测服务暂时不可用，请稍后重试；如持续失败，请联系客服处理"
LLM_TIMEOUT_REASON = "预测服务响应超时，请稍后重试；如持续失败，请联系客服处理"
LLM_BAD_RESPONSE_REASON = "预测服务返回异常，请稍后重试；如持续失败，请联系客服处理"
LLM_INCOMPLETE_REASON = "本次预测未生成完整结果，请稍后重试；如多次失败，请联系客服处理"


def llm_failure_reason(status_code: int | None = None) -> str:
    """把上游状态码翻译成用户能看懂的话（余额/密钥/限流都按这一套）。

    status_code=None 表示网络层失败（连不上 / 超时以外的连接错误）。
    """
    if status_code == 429:
        return LLM_BUSY_REASON
    return LLM_UNAVAILABLE_REASON
