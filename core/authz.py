"""授权判定：单一收口，四档角色 + 行级资源。

借鉴 Octop `users/permissions.py` 的 `user_has_permission(user, key)` 单一收口
思路，但粒度不同：Octop 判的是「能不能进这个功能页」，oc-gov 判的是
「能不能对这个**单位的数据**做这个**动作**」。

设计原则（都从 Octop 搬来、又按政务场景收紧）：

1. **显式授权，默认拒绝**。任何没被明确允许的 (action, resource) 一律 deny，
   不做「默认全开」。
2. **角色继承**。leader ⊃ secretary ⊃ dept-leader ⊃ bureau，用
   `directory.role_at_least` 判，父角色自动拥有子角色的全部权限。
   秘书这一档是「看全市、能辅政、不拍板」：读口同市长，但确认办结、退回、
   改全局配置这些「代领导签字」的动作仍拦着。
3. **责任单位是行级锚点**。读督办、指标、知识库，都按 `assignee ∪
   co_assignees` 落在不在本人的分管单位集合里来判 —— 协办单位看得见、
   催得动，这是协作所需要的。
4. **写操作额外收紧，而且只认主办**。签收/进展/办结/佐证只能由「主办单位」
   的角色做（`resource["host"]`），协办单位不能替主办签收、报送。行级资源里
   同时给 `host`（主办）和 `units`（主办 ∪ 协办）就是为了这一层：读用后者，
   写用前者。

这个模块**只做判定**，不做身份解析（那是 directory 的事）、不做审计
（那是 audit 的事）、不落数据。返回 (allowed, reason)，reason 在拒绝时
非空，直接给界面和审计用。
"""

from __future__ import annotations

from typing import Any

import directory

# ── 动作 ──────────────────────────────────────────────────────────────────
# 动作名用「域.动词」命名（对齐 Octop audit 的 `user.create` 点分层风格）。
# 授权和审计共用这套词表，避免两处各写一份、对不上。

# 读
READ_METRIC = "metric.view"
READ_OVERSIGHT = "oversight.view"
READ_MEETING = "meeting.view"
READ_KNOWLEDGE = "knowledge.view"

# 写（督办流转的每个动作都单独判，因为它们的责任方不同）
OVERSIGHT_CREATE = "oversight.create"     # 建档（交办）
OVERSIGHT_SIGN = "oversight.sign"         # 签收
OVERSIGHT_PROGRESS = "oversight.progress"  # 反馈进展
OVERSIGHT_SUBMIT = "oversight.submit"      # 提交办结
OVERSIGHT_CONFIRM = "oversight.confirm"    # 确认办结（市级收口）
OVERSIGHT_REJECT = "oversight.reject"      # 退回
OVERSIGHT_URGE = "oversight.urge"         # 催办
OVERSIGHT_EVIDENCE = "oversight.evidence"  # 佐证材料原件（上传 / 删除）
OVERSIGHT_BACKFILL = "oversight.backfill"  # 给历史事件补挂原件（补凭证）
MEETING_COMMIT = "meeting.commit"          # 会议落库
MEETING_EDIT = "meeting.edit"              # 删会议、改议定事项（会进日程/提醒，市级动作）
MEETING_NOTICE = "meeting.notice"          # 导出会议通知到本机（发文口径由市领导定）
TASK_ASSIGN = "task.assign"                # 把活直接交办到某个人（如市长 → 秘书）

# 配置类：改一次影响所有人，不是「某个单位的数据」。
# 判定的输入只有角色，不看 units —— 单位口径对这些动作没有意义。
CONFIG_MODEL = "config.model"              # 模型供应商 / 当前模型 / 连通性探测
CONFIG_EXPERT = "config.expert"            # 专家名单
CONFIG_PLUGIN = "config.plugin"            # 插件开关
NOTIFY_DISPATCH = "notify.dispatch"        # 群发巡检 / 通道测试（真的会往外发消息）
NOTIFY_CONFIG = "notify.config"            # 外发通道与发送策略（webhook / SMTP / 静默 / 限额）
KNOWLEDGE_WRITE = "knowledge.write"        # 共享资料库：建库 / 上传 / 删
COMPASS_CONFIG = "compass.config"          # 城市罗盘的阈值规则（基准线 / 关注线 / 预警线）
WATCH_DEFAULTS = "workspace.defaults"      # 出厂默认关注（每个身份默认看哪几项指标）

# 身份闸门：只回答「有没有登录」，不回答「能不能动这一条」。
# 用于那些行级判定必须看请求体（资源单位）的动作 —— 闸门拿不到 units，
# 业务层 _require 拿到后还要再判一次。
GATE_SESSION = "gate.session"

# 拒绝原因里的中文动作名。写在这里而不是拼在 message 里，是为了让
# 「改模型配置需要市领导」这句话只有一份。
_ACTION_LABEL: dict[str, str] = {
    CONFIG_MODEL: "改模型配置",
    CONFIG_EXPERT: "改专家名单",
    CONFIG_PLUGIN: "改插件开关",
    NOTIFY_DISPATCH: "群发提醒",
    NOTIFY_CONFIG: "改外发通道",
    MEETING_EDIT: "改会议记录",
    COMPASS_CONFIG: "改罗盘阈值",
    WATCH_DEFAULTS: "改默认工作台关注",
}

# 只认角色的动作：市领导独占。
# 会议通知（MEETING_NOTICE）不在这里：发通知是秘书的本职，见下面的单独分支。
_LEADER_ONLY: tuple[str, ...] = (
    CONFIG_MODEL,
    CONFIG_EXPERT,
    CONFIG_PLUGIN,
    NOTIFY_DISPATCH,
    NOTIFY_CONFIG,
    MEETING_EDIT,
    # 罗盘的阈值是全市口径：改一条线，这一屏上「正常/关注/预警」对所有人同时变。
    # 给局长开这个口子等于让一个局定义全市的达标线。
    COMPASS_CONFIG,
    # 出厂默认关注同理：它决定「每个身份打开工作台先看到哪几项」，
    # 是全市口径的默认编排，不该由一个局替别人定。
    WATCH_DEFAULTS,
)

# 动作 → 它对应的督办流转 action（oversight.advance 的 action 名）。
# 用于把 authz 的授权结果和 oversight 的动作名对上。
ADVANCE_ACTION_MAP: dict[str, str] = {
    OVERSIGHT_SIGN: "签收",
    OVERSIGHT_PROGRESS: "反馈进展",
    OVERSIGHT_SUBMIT: "提交办结",
    OVERSIGHT_CONFIRM: "确认办结",
    OVERSIGHT_REJECT: "退回",
    OVERSIGHT_URGE: "催办",
}

# 反向：oversight.advance 的中文动作名 → authz 动作常量。
# _advance 拿到的是「签收/反馈进展/...」这种中文名，用这个映射找到授权动作。
ACTION_FROM_ZH: dict[str, str] = {v: k for k, v in ADVANCE_ACTION_MAP.items()}

# 拒绝原因里要点出具体动作（「签收」「提交办结」才说得清是哪一步被挡）。
# 从 ADVANCE_ACTION_MAP 派生而不是另写一份中文：改了动作名不会两处对不上。
_WRITE_LABEL: dict[str, str] = {
    a: ADVANCE_ACTION_MAP[a]
    for a in (OVERSIGHT_SIGN, OVERSIGHT_PROGRESS, OVERSIGHT_SUBMIT)
}


def _own_units(scope: dict[str, Any]) -> tuple[str, ...]:
    return tuple(scope.get("units") or ())


def _unit_in_scope(scope: dict[str, Any], units: tuple[str, ...]) -> bool:
    """资源涉及的单位，是否落在本人的分管范围内。leader（全市）恒真。"""
    if scope.get("is_citywide"):
        return True
    own = set(_own_units(scope))
    if not own:
        return False  # 非全市、又没有分管单位 = 什么都不该看到
    return any(u in own for u in units)


def _role_ok(scope: dict[str, Any], minimum: str) -> bool:
    return directory.role_at_least(scope.get("role", ""), minimum)


# ── 判定 ──────────────────────────────────────────────────────────────────
def can(
    scope: dict[str, Any],
    action: str,
    resource: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """是否允许 scope 对应的人对 resource 执行 action。

    `scope` 来自 `directory.person_scope(pid)`。
    `resource` 是行级对象，不同动作需要不同的字段：
      - oversight 读 / metric / knowledge：`{"units": (责任单位, ...)}`，
        主办 ∪ 协办都算
      - oversight 写（签收/进展/办结/佐证/补挂）：`{"host": 主办单位, ...}`，
        **只认主办**；`units` 在这几个动作上不参与判定
      - meeting.*：无需 units（会议是市级动作）

    返回 (allowed, reason)。allowed=False 时 reason 是一句可直接给界面/审计
    的中文。
    """
    resource = resource or {}
    units = tuple(str(u) for u in (resource.get("units") or ()) if str(u))

    # ── 读：按责任单位行级过滤 ──
    if action == READ_METRIC or action == READ_KNOWLEDGE:
        # 指标/知识库：只要涉及的单位有一个落在分管范围即可见。
        if not units or _unit_in_scope(scope, units):
            return True, ""
        return False, f"不是分管范围内的{'指标' if action == READ_METRIC else '记录'}。"

    if action == READ_OVERSIGHT:
        if _unit_in_scope(scope, units):
            return True, ""
        return False, "不是分管范围内的督办事项。"

    if action == READ_MEETING:
        # 会议是全市可见的（参会/主持另按职务过滤，见 schedule.py），这里不拦。
        return True, ""

    # ── 写：督办建档/流转 ──
    if action == OVERSIGHT_CREATE:
        # 建档（交办）是市级动作：leader 可建，dept-leader 只能给自己分管单位建。
        if _role_ok(scope, directory.ROLE_LEADER):
            return True, ""
        if _role_ok(scope, directory.ROLE_DEPT_LEADER) and (
            not units or _unit_in_scope(scope, units)
        ):
            return True, ""
        return False, "只有市领导或分管领导能给分管单位建档交办。"

    if action in (OVERSIGHT_SIGN, OVERSIGHT_PROGRESS, OVERSIGHT_SUBMIT, OVERSIGHT_EVIDENCE):
        # 签收/进展/办结/佐证：**主办单位**自己的动作，看 `host` 不看 `units`。
        #
        # 为什么要把协办挡在外面：签收是对「这件事由我这个单位主办」的承认。
        # 协办单位签了，责任就落到错的单位头上，后面追起来一案两主。报送进展、
        # 提交办结、上传佐证同理 —— 那都是主办对外的一个口径，协办替他递一份
        # 「现场照片」进去，等于替人伪造报送材料。
        #
        # 协办不是没事可做：看得到这条账（读口按主办 ∪ 协办收窄）、催得动
        # （OVERSIGHT_URGE 仍按 units 判）。只读 + 催办，边界清楚。
        host = str(resource.get("host") or "").strip()
        if not host:
            # 显式拒绝而不是回落到 units：一回落就等于「主办协办随便谁都能签」，
            # 正是这条规则要堵的口子。宁可让调用方报错补字段，也不要静默放宽。
            return False, "事项缺少主办单位，无法判定签收权限。"
        if _unit_in_scope(scope, (host,)):
            return True, ""
        if action == OVERSIGHT_EVIDENCE:
            return False, f"这是{host}主办的事项：佐证材料由主办单位报送，协办单位不能替主办上传。"
        return False, f"这是{host}主办的事项：{_WRITE_LABEL.get(action, '这一操作')}只能由主办单位做，协办单位不能替主办签收。"

    if action == OVERSIGHT_CONFIRM:
        # 确认办结是市级收口动作，只有市领导能做。
        if _role_ok(scope, directory.ROLE_LEADER):
            return True, ""
        return False, "确认办结需要市领导。"

    if action == OVERSIGHT_BACKFILL:
        # 给历史事件补挂原件。这是**事后补凭证**，不改状态、不改结论，
        # 但它改的是已经发生过的记录，所以按「谁在什么状态下可以改历史」分三档：
        #
        # 待审核：一律不补。审核的人看的正是已提交的那一份，中途补一份进去，
        #   批的和看到的就不是一份东西了 —— 等批完或被退回再说。
        # 已办结：只剩市级能补。责任单位给自己补一份事后凭证，等于自己给自己
        #   做背书；这条链已闭环，动它要有第三方。
        # 办理中 / 待签收：同上传佐证口径（主办单位 + 分管领导 + 市领导）。
        #   事情还没结束，经手人手上有什么就补什么，不必惊动市里。
        #   同样只认主办：补挂进来的是主报材料的一部分，协办不能替主办往里塞。
        status = str(resource.get("status") or "")
        if status == "待审核":
            return False, "待审核中不能补挂佐证：审核的是已提交的那份材料，等批完或退回后再补。"
        if status == "已办结":
            if _role_ok(scope, directory.ROLE_SECRETARY) or _role_ok(scope, directory.ROLE_LEADER):
                return True, ""
            return False, "已办结事项补挂凭证要市领导或秘书操作 —— 责任单位不能给自己补事后凭证。"
        host = str(resource.get("host") or "").strip()
        target = (host,) if host else units
        if not target:
            return False, "事项缺少责任单位，无法判定补挂权限。"
        if _unit_in_scope(scope, target):
            return True, ""
        if host:
            return False, f"这是{host}主办的事项：补挂佐证由主办单位做，协办单位不能替主办补录。"
        return False, "不能替非分管单位补挂佐证材料。"

    if action == OVERSIGHT_REJECT:
        # 退回是审方动作：领导（市领导 + 分管领导）可退回，但**只能退自己
        # 分管单位的事项** —— 和签收/催办同口径。早先这里只判角色不判单位，
        # 结果是常务副市长能退回环保局的办结单（他连看都看不到那一条），
        # 权限比"看得到才退得回"还宽，属于逻辑倒挂。
        #
        # 秘书不算「审方」：他排在 dept-leader 之上（全市），如果只按等级判，
        # 就会出现「秘书能退任何单位的单」。退回是代领导签批，明确不给。
        if scope.get("role") == directory.ROLE_SECRETARY:
            return False, "退回要领导签批：秘书可以催办，不能替领导退单。"
        if not _role_ok(scope, directory.ROLE_DEPT_LEADER):
            return False, "退回需要领导。"
        if not units:
            return False, "事项缺少责任单位，无法判定退回权限。"
        if _unit_in_scope(scope, units):
            return True, ""
        return False, "不能退回非分管单位的事项。"

    if action == OVERSIGHT_URGE:
        # 催办：领导可催（全市/分管），局长只能催自己单位。
        if not units or _unit_in_scope(scope, units):
            return True, ""
        return False, "不能催办非分管单位的事项。"

    if action == MEETING_COMMIT:
        # 会议落库是市级动作（会进日程、进提醒）。秘书替市长排会正是本职，
        # 所以这一条给到 secretary 及以上；删会/改议定事项（MEETING_EDIT）
        # 仍只给市领导 —— 那动的是主档。
        if _role_ok(scope, directory.ROLE_SECRETARY):
            return True, ""
        return False, "会议落库需要市领导或秘书。"

    if action == MEETING_NOTICE:
        # 发会议通知：定时间地点、发出去、收参会回执，本来就是秘书干的活。
        if _role_ok(scope, directory.ROLE_SECRETARY):
            return True, ""
        return False, "导出会议通知需要市领导或秘书。"

    if action == TASK_ASSIGN:
        # 把活直接派给某个人（而不是单位）：不写台账、不走签收，收到的人按日程办。
        # 只给市领导 —— 秘书能替市长排会、发通知，但不能替市长给别人派活；
        # 分管领导也一样，他能派的是自己分管的单位（OVERSIGHT_CREATE）。
        if _role_ok(scope, directory.ROLE_LEADER):
            return True, ""
        return False, "给人直接交办需要市领导。"

    # ── 配置类：不分单位，只看角色 ──
    if action in _LEADER_ONLY:
        # 这些动作改的是全局共享状态（模型与 api_key、专家名单、插件开关、
        # 群发通道、会议主档）。给分管领导或局长开这个口子没有正当场景：
        # 谁能改 api_key，谁就能把所有人的提问导到自己的服务器上。
        if _role_ok(scope, directory.ROLE_LEADER):
            return True, ""
        return False, f"{_ACTION_LABEL.get(action, action)}需要市领导。"

    if action == KNOWLEDGE_WRITE:
        # 共享资料库：登录即可写，匿名不行。这里不按单位判 —— 库是所有人共用的，
        # 没有「这个单位的库」这种切法，硬切只会让人传完看不到自己传的东西。
        if _role_ok(scope, directory.ROLE_BUREAU):
            return True, ""
        return False, "上传文档的写入需要登录。"

    if action == GATE_SESSION:
        # 身份闸门：有角色就放行。行级判定不在这里做（闸门看不到 units）。
        if _role_ok(scope, directory.ROLE_BUREAU):
            return True, ""
        return False, "未登录：请先在右上角登录身份。"

    # 未知动作：显式拒绝（对齐 Octop `user_has_permission` 对未知 key 返回 False）。
    return False, f"未注册的动作：{action}。"


def deny_reason(action: str) -> str:
    """给审计/日志用的简短拒绝原因（can() 里 reason 可能含资源上下文，这里给纯净版）。"""
    return "denied"
