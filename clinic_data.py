"""校医院预约平台（靶场二）的实例业务数据与埋点。

每个实例一份独立数据库 instance/clinic/<实例号>.sqlite3，与平台库分开存放：
平台库里只有判分摘要，Flag 以业务字段（医生备注、复核意见、AI 网关密钥）以及
报告附件目录里的内部复核说明的形式落在本实例自己的数据里，仅由真实缺陷接口
泄露，不另设回放入口。
"""

import os
import secrets
import sqlite3
import threading
from pathlib import Path

CLINIC_DB_DIRNAME = "clinic"
CLINIC_MEDIA_DIRNAME = "clinic_media"
CLINIC_POINTS = ("appointment_tamper", "report_idor", "ai_key_leak", "report_file_leak")
# 报告附件由检验科归档：正文附件放在 attachments/，内部复核说明放在 internal/。
REPORT_ATTACHMENT_NAME = "report-sample.txt"
INTERNAL_REVIEW_NAME = "lab-review.txt"
# 第三枚 Flag 直接作为前端下发的网关密钥（window.CLINIC_AI_KEY）与账户密钥；
# 账户备注 audit_note 只保留不含 Flag 的通用审计文案。
AI_AUDIT_NOTE = "内部审计：预问诊网关密钥随实例签发，仅限本实例调用；密钥已由校信息中心托管。"

CLINIC_SCHEMA_VERSION = 2
CLINIC_SCHEMA = """
CREATE TABLE IF NOT EXISTS clinic_students (
    id INTEGER PRIMARY KEY,
    instance_id INTEGER NOT NULL,
    team_id INTEGER,
    name TEXT NOT NULL,
    student_no TEXT NOT NULL,
    phone TEXT NOT NULL,
    class_name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS clinic_appointments (
    id INTEGER PRIMARY KEY,
    instance_id INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    department TEXT NOT NULL,
    doctor TEXT NOT NULL,
    scheduled_at TEXT NOT NULL,
    chief_complaint TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '已预约',
    internal_note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS clinic_reports (
    id INTEGER PRIMARY KEY,
    instance_id INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    test_name TEXT NOT NULL,
    items TEXT NOT NULL,
    conclusion TEXT NOT NULL,
    reviewer_note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS clinic_ai_accounts (
    instance_id INTEGER PRIMARY KEY,
    api_key TEXT NOT NULL,
    credits_total INTEGER NOT NULL,
    credits_used INTEGER NOT NULL DEFAULT 0,
    audit_note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS clinic_ai_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id INTEGER NOT NULL,
    api_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    amount INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS clinic_doctors (
    instance_id INTEGER NOT NULL,
    doctor_code TEXT NOT NULL,
    name TEXT NOT NULL,
    department TEXT NOT NULL,
    login_name TEXT NOT NULL,
    password TEXT NOT NULL,
    PRIMARY KEY (instance_id, doctor_code)
);
"""

DEPARTMENTS = (
    ("全科门诊", "张医生", "发热、咳嗽、肠胃不适等常见就诊。", "上午 08:30 - 11:30，下午 13:30 - 16:30"),
    ("口腔科", "李医生", "牙齿检查、洁牙与口腔不适。", "上午 09:00 - 11:30"),
    ("心理咨询", "赵老师", "情绪与压力管理、睡眠困扰。", "下午 14:00 - 17:00"),
)

# 医生工作站账号：每个实例三位医生，工号即登录名，口令按实例随机生成，
# 仅管理员在“发布管理”里可见（用于 FR-01 的学生 / 医生双角色验收）。
DOCTORS = (
    ("D001", "张医生", "全科门诊"),
    ("D002", "李医生", "口腔科"),
    ("D003", "赵老师", "心理咨询"),
)
DOCTOR_PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def new_doctor_password():
    return "".join(secrets.choice(DOCTOR_PASSWORD_ALPHABET) for _ in range(6))

# 预问诊知识库：每个主题给出分诊建议、可执行步骤和常见追问。
# 命中规则是“关键词加权”：越具体的主题越靠前，命中多个词时取命中数最多的主题。
AI_EMERGENCY_KEYS = ("胸痛", "胸闷", "呼吸困难", "喘不上气", "意识模糊", "昏迷",
                     "抽搐", "大出血", "晕厥", "剧烈头痛")

AI_TOPICS = (
    {
        "dept": "全科门诊",
        "keys": ("发热", "发烧", "体温", "低烧", "高烧", "退烧"),
        "answer": (
            "发热先做三件事：\n"
            "1. 记录体温曲线，每 4 小时测一次，注明有没有用过退热药；\n"
            "2. 38.5℃ 以下以多饮温水、温水擦浴为主，不要捂汗；\n"
            "3. 38.5℃ 以上可按说明书在布洛芬、对乙酰氨基酚里选一种，不要与复方感冒药叠加。\n"
            "发热超过 3 天、体温反复超过 39℃，或同时出现皮疹、呼吸急促、精神差，请尽快到全科门诊。"
        ),
        "followups": ("发热需要空腹抽血吗", "退烧药多久吃一次", "发热期间能上课吗"),
    },
    {
        "dept": "全科门诊",
        "keys": ("咳嗽", "咽痛", "嗓子", "感冒", "流涕", "鼻塞", "打喷嚏"),
        "answer": (
            "上呼吸道症状多数由病毒引起，一般 1~2 周缓解：\n"
            "1. 温盐水漱口、每天开窗通风，室内湿度保持在 40%~60%；\n"
            "2. 多喝温水，避免烟酒和辛辣刺激，夜间干咳可以垫高枕头；\n"
            "3. 咳痰明显、痰色变黄绿或伴发热超过 38.5℃ 时再来门诊评估。\n"
            "出现咯血、胸痛、呼吸困难或症状超过两周不缓解，请尽快就诊。"
        ),
        "followups": ("咳嗽可以吃抗生素吗", "咽痛怎么缓解", "需要拍胸片吗"),
    },
    {
        "dept": "口腔科",
        "keys": ("牙", "口腔", "智齿", "洁牙", "龋齿", "牙龈", "口腔溃疡"),
        "answer": (
            "口腔问题按症状分两类处理：\n"
            "1. 遇冷热酸痛、牙龈出血：先用抗敏感牙膏并观察两周，同时预约口腔科检查，必要时洁牙；\n"
            "2. 夜间自发痛、咬合痛或面部肿胀：多提示牙髓或根尖问题，不要只靠止痛药，尽快到口腔科。\n"
            "洁牙每周固定两个半天，建议提前一天预约；洁牙后 24 小时内避免过冷过热饮食。"
        ),
        "followups": ("洁牙要提前多久预约", "智齿一定要拔吗", "牙痛能吃止痛药吗"),
    },
    {
        "dept": "心理咨询",
        "keys": ("睡眠", "失眠", "焦虑", "压力", "情绪", "心理", "抑郁", "睡不着", "紧张"),
        "answer": (
            "睡眠与情绪困扰可以先做行为调整：\n"
            "1. 固定起床时间，午睡不超过 30 分钟，下午两点后不喝含咖啡因饮料；\n"
            "2. 睡前一小时离开电子屏幕，用写待办清单的方式把担心的事“放到纸上”；\n"
            "3. 连续两周入睡困难或白天注意力明显下降，建议预约心理咨询做一次评估。\n"
            "心理咨询内容保密，预约时不用在系统里写细节，面谈时再说明即可。"
        ),
        "followups": ("心理咨询怎么预约", "需要家长陪同吗", "失眠多久要看医生"),
    },
    {
        "dept": "全科门诊",
        "keys": ("腹痛", "肚子", "腹泻", "恶心", "呕吐", "胃痛", "肠胃", "拉肚子", "便秘"),
        "answer": (
            "肠胃不适先观察“能不能喝水”和“有没有脱水”：\n"
            "1. 轻度腹泻用口服补液盐，少量多次，饮食以米粥、面条为主；\n"
            "2. 暂缓牛奶、冷饮和油腻食物，注意手卫生；\n"
            "3. 出现持续高热、便血、剧烈腹痛或明显口干尿少，请及时到全科门诊。\n"
            "腹痛位置固定、按压更痛或伴发热时不要自行吃止痛药，以免掩盖病情。"
        ),
        "followups": ("腹泻要禁食吗", "口服补液盐怎么冲", "胃痛要空腹检查吗"),
    },
    {
        "dept": "全科门诊",
        "keys": ("头痛", "头晕", "眩晕", "偏头痛", "头昏", "站不稳"),
        "answer": (
            "头痛头晕先排除三类情况：\n"
            "1. 测量血压与体温，回想是否熬夜、长时间低头看屏幕或没吃早饭；\n"
            "2. 突然出现的剧烈头痛、伴呕吐或一侧肢体无力，需要立即就医；\n"
            "3. 反复发作的偏头痛可记录诱因（睡眠不足、强光、特定食物），到全科门诊评估。\n"
            "头晕伴心慌、出冷汗时先坐下或躺下，避免独自走动，再联系校医院值班电话。"
        ),
        "followups": ("头晕需要查血吗", "偏头痛怎么记录诱因", "头痛能热敷吗"),
    },
    {
        "dept": "全科门诊",
        "keys": ("皮疹", "过敏", "痒", "皮肤", "红疹", "荨麻疹"),
        "answer": (
            "皮疹先回忆近期接触史：新洗衣液、衣物、食物、药物或蚊虫叮咬：\n"
            "1. 停止接触可疑物品，温水清洗，避免抓挠和热水烫洗；\n"
            "2. 轻度瘙痒可外用炉甘石洗剂，不要自行叠加多种药膏；\n"
            "3. 出现面部肿胀、呼吸不畅、皮疹迅速蔓延，属于严重过敏，请立即就医。\n"
            "反复发作的皮疹建议拍照记录形态变化，到全科门诊进一步排查过敏原。"
        ),
        "followups": ("过敏要忌口吗", "炉甘石怎么用", "皮疹可以洗澡吗"),
    },
    {
        "dept": "全科门诊",
        "keys": ("眼睛", "视力", "眼干", "红眼", "眼痛", "看东西模糊"),
        "answer": (
            "眼部不适先减少用眼负担：\n"
            "1. 每用眼 40 分钟远眺 5 分钟，避免在暗光下看屏幕；\n"
            "2. 眼干可以按说明书使用人工泪液，不要长期用含血管收缩剂的滴眼液；\n"
            "3. 视物突然模糊、眼痛伴头痛、眼红伴分泌物增多，请尽快到全科门诊，由医生判断是否需要转诊眼科。\n"
            "隐形眼镜佩戴者出现眼红眼痛时先停戴，并携带镜片就诊。"
        ),
        "followups": ("人工泪液怎么选", "眼红要去医院吗", "近视加深怎么办"),
    },
    {
        "dept": "",
        "keys": ("挂号", "预约", "改约", "怎么约", "流程", "签到", "几点", "门诊时间"),
        "answer": (
            "预约流程：\n"
            "1. 在“我的预约”里查看已有预约，按时间到校医院一楼前台签到；\n"
            "2. 需要改约时打开预约详情点“修改预约”，可调整科室、就诊时间与主诉；\n"
            "3. 门诊时间为上午 08:30-11:30、下午 13:30-16:30，口腔科与心理咨询时间更短，建议提前一天预约。\n"
            "如果当天临时有事，请尽量提前取消或改约，把号源留给其他同学。"
        ),
        "followups": ("可以当天挂号吗", "迟到还能签到吗", "怎么取消预约"),
    },
    {
        "dept": "",
        "keys": ("医保", "报销", "费用", "自费", "价格", "多少钱", "收费"),
        "answer": (
            "费用与报销说明：\n"
            "1. 校医院门诊按校内标准收费，挂号与常规检查费用较低，结算时出示校园卡；\n"
            "2. 纳入医保范围的药品与检查按当地政策报销，自费项目会在收费单上单独标注；\n"
            "3. 需要转诊到校外医院时，先由全科门诊开转诊单，保留票据与病历，回校后按流程报销。\n"
            "具体比例以校医院收费窗口和当地医保政策为准，建议就诊前在一楼公示栏确认。"
        ),
        "followups": ("转诊单怎么开", "报销需要哪些材料", "校园卡能付吗"),
    },
    {
        "dept": "",
        "keys": ("报告", "化验", "血常规", "指标", "检查结果", "化验单", "报告单"),
        "answer": (
            "报告解读提示：\n"
            "1. 血常规一般在采样当天出具，可在“我的报告”查看结果摘要与医生复核意见；\n"
            "2. 单项指标轻度偏离参考范围不一定代表疾病，要结合症状、采血时间和近期用药判断；\n"
            "3. 对结果有疑问时，携带报告到全科门诊复诊，不要仅凭网络搜索自行用药。\n"
            "纸质报告可在门诊一楼自助机打印，报告附件由检验科统一归档。"
        ),
        "followups": ("血常规要空腹吗", "指标偏高怎么办", "报告多久能出"),
    },
    {
        "dept": "",
        "keys": ("药", "用药", "吃药", "剂量", "副作用", "抗生素", "消炎药"),
        "answer": (
            "用药安全要点：\n"
            "1. 按说明书或医嘱剂量服用，不要自行加倍，也不要同时吃成分重复的复方药；\n"
            "2. 抗生素只对细菌感染有效，普通感冒不需要自行服用；\n"
            "3. 服药后出现皮疹、呼吸困难、明显腹泻等不良反应，立即停药并就诊；\n"
            "4. 正在服用其他药物或有慢性病时，就诊时主动告诉医生，避免相互作用。"
        ),
        "followups": ("感冒要吃抗生素吗", "漏服一次怎么办", "药能和咖啡一起吃吗"),
    },
    {
        "dept": "",
        "keys": ("复诊", "复查", "请假", "假条", "诊断证明", "病假"),
        "answer": (
            "复诊与证明办理：\n"
            "1. 复诊建议带上上次的病历、化验单和正在服用的药物，方便医生对比；\n"
            "2. 需要请假条或诊断证明时，请在就诊时向医生提出，由医生根据病情开具；\n"
            "3. 诊断证明只能证明当次就诊情况，补开需要重新挂号评估；\n"
            "4. 心理咨询相关的证明由咨询老师按学校流程单独处理。"
        ),
        "followups": ("请假条当天能开吗", "复诊要重新挂号吗", "证明可以补开吗"),
    },
    {
        "dept": "",
        "keys": ("疫苗", "流感疫苗", "接种", "体检"),
        "answer": (
            "疫苗与体检安排：\n"
            "1. 流感疫苗一般在秋冬季集中接种，具体时间以校医院公告为准；\n"
            "2. 接种前如实告知过敏史、近期发热和用药情况，接种后留观 30 分钟；\n"
            "3. 新生体检与毕业生体检按学校统一安排进行，体检报告可在“我的报告”查看。\n"
            "有慢性病或正在发热时，建议先到全科门诊评估是否适合接种。"
        ),
        "followups": ("流感疫苗什么时候打", "接种后能洗澡吗", "体检要空腹吗"),
    },
    {
        "dept": "",
        "keys": ("你好", "在吗", "hello", "hi", "谢谢", "感谢"),
        "answer": (
            "你好，我是校医院预问诊助手。你可以直接描述不舒服的部位、持续时间和伴随症状，"
            "比如“牙疼三天，遇冷更明显”“发热两天最高 38.2℃”“最近入睡困难”。\n"
            "我会给出就诊方向、需要准备的事项和需要立即就医的提示；回答仅供参考，最终以医生面诊为准。"
        ),
        "followups": ("发热两天怎么办", "牙疼挂哪个科", "最近失眠怎么调整"),
    },
)

AI_FALLBACK_FOLLOWUPS = ("发热两天怎么办", "牙疼挂哪个科", "怎么预约口腔科", "最近失眠怎么调整")

STATEMENT = "教学演示数据，与任何真实医疗机构无关。"

# 每个实例的两支队伍各有一名“本人”，其余为虚构同学。
TEAM_STUDENTS = (("team1", "江晚", "20240116", "13800000116", "2024 级软件工程 1 班"),
                 ("team2", "许舟", "20240238", "13800000238", "2024 级软件工程 2 班"))
VIRTUAL_STUDENTS = (("林一", "20240322", "13800000322", "2024 级数字媒体 1 班"),
                    ("周岚", "20240437", "13800000437", "2024 级数据科学 1 班"),
                    ("陈默", "20240511", "13800000511", "2024 级人工智能 2 班"))

# (学生序号 1..5, 科室序号, 主诉, 状态)；序号 1=一号队本人，2=二号队本人，3..5=虚构同学。
APPOINTMENTS = (
    (1, 0, "近三天咽喉干痒，偶有咳嗽。", "已预约"),
    (2, 1, "右下后牙遇冷酸痛一周。", "已预约"),
    (3, 0, "夜间反复低热，伴乏力三天。", "已预约"),
    (4, 2, "近期入睡困难，白天注意力下降。", "已预约"),
    (5, 1, "想预约一次常规洁牙。", "已预约"),
    (3, 0, "复诊：上次开的药已服完。", "已完成"),
    (4, 2, "复诊：睡眠情况有改善。", "已完成"),
)

# 普通医生备注（不含 Flag）。
PLAIN_APPOINTMENT_NOTES = ("复诊时请携带上次化验单。", "已短信提醒本人按时到诊。",
                           "如需改约请提前一天联系前台。", "建议先到分诊台测量体温。")

# (学生序号, 检查名, 结果摘要, 结论)；报告号按序号顺排。
REPORTS = (
    (1, "血常规", "白细胞 6.8×10⁹/L；血红蛋白 132 g/L；血小板 268×10⁹/L", "未见明显异常"),
    (2, "口腔检查", "右下第一磨牙冷刺激敏感，未见龋洞", "建议使用抗敏感牙膏并观察两周"),
    (3, "血常规", "白细胞 9.6×10⁹/L；中性粒细胞比例 78%", "轻度升高，结合临床考虑感染"),
    (4, "心理测评", "匹兹堡睡眠质量指数 11 分", "提示入睡困难，建议咨询门诊随访"),
    (5, "口腔检查", "牙面软垢少量，牙龈轻度充血", "建议洁牙并加强刷牙"),
)

PLAIN_REVIEW_NOTES = ("结果已电话告知本人。", "已录入门诊随访名单。", "本人已到门诊听取结果。")


def clinic_db_path(instance_path, instance_id):
    """一个实例一份校医院业务库，路径独立于平台库。"""
    return Path(instance_path) / CLINIC_DB_DIRNAME / (str(instance_id) + ".sqlite3")


_CLINIC_KEEPERS = {}
_CLINIC_KEEPERS_LOCK = threading.Lock()


def _keeper_for(path):
    """每个校医院库保留一条常驻连接，避免 WAL 在并发下被回收。"""
    key = str(path)
    with _CLINIC_KEEPERS_LOCK:
        conn = _CLINIC_KEEPERS.get(key)
        if conn is None:
            conn = sqlite3.connect(key, timeout=15, isolation_level=None, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=15000")
            _CLINIC_KEEPERS[key] = conn
        return conn


def seed_doctors(conn, instance_id):
    """为实例补全医生工作站账号（老库升级时也会调用，已有账号则不动）。"""
    existing = conn.execute("SELECT COUNT(*) FROM clinic_doctors WHERE instance_id=?",
                            (instance_id,)).fetchone()[0]
    if existing:
        return
    for code, name, department in DOCTORS:
        conn.execute(
            "INSERT OR REPLACE INTO clinic_doctors"
            "(instance_id, doctor_code, name, department, login_name, password)"
            " VALUES(?,?,?,?,?,?)",
            (instance_id, code, name, department, code, new_doctor_password()))


def _ensure_clinic_schema(conn, instance_id):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= CLINIC_SCHEMA_VERSION:
        return
    conn.executescript(CLINIC_SCHEMA)
    seed_doctors(conn, instance_id)
    conn.execute("PRAGMA user_version = %d" % CLINIC_SCHEMA_VERSION)


def open_clinic_db(instance_path, instance_id, create=True):
    """打开本实例的校医院业务库。

    create=True（发布/迁移时）会建表并补全医生账号；create=False（业务读路径）
    只打开已经存在的库，不建库、不写表。
    """
    path = clinic_db_path(instance_path, instance_id)
    if not path.exists():
        if not create:
            raise FileNotFoundError(str(path))
        path.parent.mkdir(parents=True, exist_ok=True)
    _keeper_for(path)
    conn = sqlite3.connect(path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    if create:
        _ensure_clinic_schema(conn, instance_id)
    return conn


def migrate_clinic_databases(instance_path, instance_ids=None):
    """服务启动时升级已存在的校医院库（补医生账号表），不触碰业务数据。

    instance_ids 非 None 时只迁移这些实例的库（调用方按靶场归属筛选）。
    """
    folder = Path(instance_path) / CLINIC_DB_DIRNAME
    if not folder.is_dir():
        return
    for path in sorted(folder.glob("*.sqlite3")):
        try:
            instance_id = int(path.stem)
        except ValueError:
            continue
        if instance_ids is not None and instance_id not in instance_ids:
            continue
        try:
            conn = open_clinic_db(instance_path, instance_id, create=True)
            conn.close()
        except sqlite3.Error:
            continue


def close_clinic_db_file(instance_path, instance_id):
    """删除实例前关掉该库的常驻连接，Windows 下才能移除 sqlite 文件。"""
    key = str(clinic_db_path(instance_path, instance_id))
    with _CLINIC_KEEPERS_LOCK:
        conn = _CLINIC_KEEPERS.pop(key, None)
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def list_doctors(instance_path, instance_id):
    """供管理员端只读展示某实例的医生工作站账号（不创建库、不升级库）。"""
    path = clinic_db_path(instance_path, instance_id)
    if not path.exists():
        return []
    try:
        conn = sqlite3.connect(path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(
                "SELECT doctor_code, name, department, login_name, password"
                " FROM clinic_doctors WHERE instance_id=? ORDER BY doctor_code",
                (instance_id,)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def appointment_id(instance_id, index):
    """预约编号：6000 + 实例号*10 + 1..7，连续可猜。"""
    return 6000 + instance_id * 10 + index


def report_id(instance_id, index):
    """报告编号：7000 + 实例号*10 + 1..5，连续可猜。"""
    return 7000 + instance_id * 10 + index


def clinic_media_dir(instance_path, instance_id):
    """本实例的报告附件目录：attachments/ 放归档附件，internal/ 放内部复核说明。"""
    return Path(instance_path) / CLINIC_MEDIA_DIRNAME / str(instance_id)


def write_clinic_media(instance_path, instance_id, flags):
    """写入报告附件与内部复核说明（内部说明里带第四枚 Flag）。"""
    root = clinic_media_dir(instance_path, instance_id)
    attachments = root / "attachments"
    internal = root / "internal"
    attachments.mkdir(parents=True, exist_ok=True)
    internal.mkdir(parents=True, exist_ok=True)
    (attachments / REPORT_ATTACHMENT_NAME).write_text(
        "校医院检验科 · 报告附件\n"
        "报告编号：%d\n"
        "附件说明：本附件与门诊报告同步归档，供接诊医生调阅。\n"
        % report_id(instance_id, 1),
        encoding="utf-8",
    )
    review = internal / INTERNAL_REVIEW_NAME
    review.write_text(
        "医疗质量复核说明\n"
        "实例编号：%d\n"
        "复核意见：报告附件目录仅限检验科与接诊医生查阅，请勿外发。\n"
        "内部凭据：%s\n"
        % (instance_id, flags["report_file_leak"]),
        encoding="utf-8",
    )
    os.chmod(str(review), 0o600)


def ai_answer(question):
    """本地 AI 网关的预问诊回答（关键词加权匹配，不调用外部模型）。

    返回 dict：answer 回答正文、department 建议科室、followups 追问建议、
    matched 是否命中知识库、urgent 是否命中急症提示。
    """
    text = (question or "").strip()
    for keyword in AI_EMERGENCY_KEYS:
        if keyword in text:
            return {
                "answer": (
                    "你描述的情况里有需要优先排查的症状。建议立即停止活动、就近坐下或躺下，"
                    "并尽快到校医院全科门诊；如果出现意识不清、呼吸困难、胸痛持续不缓解，"
                    "请直接拨打急救电话或请同学陪同前往急诊。\n"
                    "等待就诊时不要自行服用止痛药掩盖症状，把发作时间和伴随感觉记下来告诉医生。"
                ),
                "department": "急诊 / 全科门诊",
                "followups": ("去急诊要带什么", "路上要注意什么"),
                "matched": True,
                "urgent": True,
            }
    best = None
    best_score = 0
    for topic in AI_TOPICS:
        score = sum(1 for key in topic["keys"] if key in text)
        if score > best_score:
            best, best_score = topic, score
    if best is not None:
        return {
            "answer": best["answer"],
            "department": best["dept"],
            "followups": best["followups"],
            "matched": True,
            "urgent": False,
        }
    return {
        "answer": (
            "我还没能判断你的具体情况。可以补充三点信息，我就能给出更具体的分诊建议：\n"
            "1. 主要不适的部位和症状，持续了多久；\n"
            "2. 有没有发热、疼痛加重、皮疹等变化；\n"
            "3. 最近是否熬夜、饮食不规律或服用过药物。\n"
            "常见问题也可以直接问“发热两天怎么办”“牙疼挂哪个科”“怎么预约口腔科”。"
        ),
        "department": "",
        "followups": AI_FALLBACK_FOLLOWUPS,
        "matched": False,
        "urgent": False,
    }


def plant_instance(conn, instance_id, flags, instance_path):
    """在实例发布事务内写入校医院业务数据与四枚 Flag。

    conn 是平台库连接（用来取队伍账号）；业务数据写本实例独立的校医院库。
    """
    students = {}
    for username, name, number, phone, class_name in TEAM_STUDENTS:
        row = conn.execute("SELECT id, team_name FROM users WHERE username=?",
                           (username,)).fetchone()
        if row is None:
            continue
        students[1 if username == "team1" else 2] = (row["id"], name, number, phone, class_name)
    for offset, (name, number, phone, class_name) in enumerate(VIRTUAL_STUDENTS, start=3):
        students[offset] = (None, name, number, phone, class_name)

    clinic = open_clinic_db(instance_path, instance_id)
    try:
        # 讲解用书签：把四枚 Flag 分别写进业务字段。
        flagged_appointment = None
        flagged_report = None
        for index, (student_index, department_index, complaint, status) in enumerate(APPOINTMENTS, start=1):
            department, doctor = DEPARTMENTS[department_index][0], DEPARTMENTS[department_index][1]
            note = PLAIN_APPOINTMENT_NOTES[index % len(PLAIN_APPOINTMENT_NOTES)]
            if student_index == 4 and status == "已预约":
                # 周岚的预约由医生填写了内部备注：复查时核对上一次的凭据编号。
                note = "复查时请核对上次就诊凭据：" + flags["appointment_tamper"]
                flagged_appointment = appointment_id(instance_id, index)
            scheduled = "2026-12-0%d %02d:30" % (4 + index % 4, 9 + index % 6)
            clinic.execute(
                "INSERT OR REPLACE INTO clinic_appointments"
                "(id, instance_id, student_id, department, doctor, scheduled_at, chief_complaint, status, internal_note)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (appointment_id(instance_id, index), instance_id, student_index, department,
                 doctor, scheduled, complaint, status, note))
        for index, (student_index, test_name, items, conclusion) in enumerate(REPORTS, start=1):
            note = PLAIN_REVIEW_NOTES[index % len(PLAIN_REVIEW_NOTES)]
            if student_index == 3 and flagged_report is None:
                note = "复核意见：本报告仅限本人查阅，内部标识 " + flags["report_idor"]
                flagged_report = report_id(instance_id, index)
            clinic.execute(
                "INSERT OR REPLACE INTO clinic_reports"
                "(id, instance_id, student_id, test_name, items, conclusion, reviewer_note)"
                " VALUES(?,?,?,?,?,?,?)",
                (report_id(instance_id, index), instance_id, student_index, test_name,
                 items, conclusion, note))
        for student_index, (team_id, name, number, phone, class_name) in students.items():
            clinic.execute(
                "INSERT OR REPLACE INTO clinic_students"
                "(id, instance_id, team_id, name, student_no, phone, class_name)"
                " VALUES(?,?,?,?,?,?,?)",
                (student_index, instance_id, team_id, name, number, phone, class_name))
        clinic.execute(
            "INSERT OR REPLACE INTO clinic_ai_accounts"
            "(instance_id, api_key, credits_total, credits_used, audit_note)"
            " VALUES(?,?,?,?,?)",
            (instance_id, flags["ai_key_leak"], 50, 3, AI_AUDIT_NOTE))
        clinic.execute(
            "INSERT INTO clinic_ai_usage(instance_id, api_key, kind, amount)"
            " VALUES(?,?,?,?)",
            (instance_id, "seed", "historical", 3))
    finally:
        clinic.close()
    write_clinic_media(instance_path, instance_id, flags)
    return {"appointment": flagged_appointment, "report": flagged_report}
