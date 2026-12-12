# -*- coding: utf-8 -*-
"""Seed 6 个客户案例（隐去客户名），替换官网演示场景。

来源：这个文件原先只存在于生产服务器的 `content/management/commands/` 下，
2026-11-06 14:54 在生产执行过一次 —— 线上 6 条案例全部由它写入，demo 案例当时已全部删除。
2026-12-12 收编进仓库（此前版本库没有它，线上案例等于没有可重建的数据源）。

重跑的后果（所以不要随手跑）：
- 6 条案例按本文件的内容覆盖更新，`published_at` 会被重置为当前时间；
- 加 `--purge-demo` 会**无条件删除所有 case_type='demo' 的案例**，不可恢复。

CASES 是线上案例的唯一数据源，改这里等于改官网内容。
"""
from django.core.management.base import BaseCommand
from django.utils import timezone
from content.models import CaseStudy, PublicationStatus

CASES = [
    {
        'slug': 'edu-family-learning',
        'title': '家长设目标即松手，孩子进步自动发生',
        'title_en': 'Parents set the goal and let go; the child progresses automatically',
        'company': '北京某教育公司',
        'company_en': 'An education company in Beijing',
        'industry': '教育',
        'industry_en': 'Education',
        'description': '奥察智能体平台编排多个学习智能体，构建家庭学习自运行中枢「积跬」。',
        'description_en': 'AgenticOrcha orchestrates multiple learning agents into a self-running family learning hub.',
        'challenge': '家长没时间盯、孩子缺自驱力、进步不可见。',
        'challenge_en': 'Parents lack time to supervise, children lack self-motivation, and progress is invisible.',
        'solution': '学习行为数据（做题/阅读/错题/打卡）→ 柯西数据平台沉淀学习认知 → 智策运营大脑生成学习决策 → 奥察多智能体自动排程、提醒、督学、导读、评改。',
        'solution_en': 'Learning behavior data becomes cognition (DataCognis), decisions (DecisionOps) and autonomous execution (AgenticOrcha): scheduling, reminders, tutoring, guided reading, grading.',
        'results': '家长每周只看趋势曲线，孩子自驱进步；主张「守护余量」而非塞满时间。',
        'results_en': 'Parents only review the trend curve weekly; the child progresses with self-drive. The principle is to protect slack time rather than fill every hour.',
        'products': ['agenticorcha', 'datacognis'],
        'case_type': 'verified',
        'business_goal': '家长设目标即松手，孩子进步自动发生',
        'business_goal_en': 'Parents set the goal and let go; the child progresses automatically',
        'company_size': '教育科技公司',
        'business_tags': ['教育', '自运行', '多智能体'],
        'workflow_before': '家长手动排日程、盯学习、批改，孩子被动执行，进步难以量化。',
        'workflow_before_en': 'Parents manually schedule, supervise and grade; children execute passively and progress is hard to measure.',
        'workflow_after': 'AI 自动排程、提醒、督学、导读、评改，家长只看趋势曲线，孩子自驱执行。',
        'workflow_after_en': 'AI automatically schedules, reminds, tutors, guides reading and grades; parents only review trends.',
        'automation_steps': ['学习行为数据自动记录', '生成学习认知（薄弱点）', '生成学习决策（练什么·怎么排）', '多智能体自动执行排程/提醒/督学/导读/评改'],
        'automation_steps_en': ['Record learning behavior', 'Derive learning cognition', 'Generate learning decisions', 'Autonomous execution by agents'],
        'human_role': '家长设定目标、确认关键决策、每周查看趋势曲线。',
        'human_role_en': 'Parents set goals, confirm key decisions and review weekly trends.',
        'metrics': [{'label': '家长每日投入', 'value': '显著减少'}],
        'testimonial': '把孩子的进步交给自运行系统，家长松手，孩子自驱。',
        'testimonial_en': 'Hand progress to a self-running system; parents let go and children self-drive.',
        'testimonial_author': '北京某教育公司',
        'display_order': 1,
        'featured': True,
    },
    {
        'slug': 'construction-site-safety',
        'title': '事故从事后追责，变成事前预警',
        'title_en': 'From post-incident accountability to pre-incident warning',
        'company': '某建筑科学研究院',
        'company_en': 'A building research institute',
        'industry': '建筑',
        'industry_en': 'Construction',
        'description': '柯西数据平台接入工地数据，奥察智能体平台驱动安全自运行闭环。',
        'description_en': 'DataCognis ingests site data; AgenticOrcha drives a self-running safety loop.',
        'challenge': '工地安全靠人工巡检看不过来，事故往往事后才追责。',
        'challenge_en': 'Manual inspection cannot cover site safety, and incidents are usually reviewed only after they happen.',
        'solution': '工地数据（GPS/传感器/视频/智能头盔）→ AI 视觉安全认知 → 风险决策 → 自动告警、派单、处置。',
        'solution_en': 'Site data (GPS, sensors, video, smart helmets) becomes AI visual safety cognition, risk decisions, and automatic alert, dispatch and handling.',
        'results': '检测→告警→工单→处置→消警的闭环在工地上自动转。',
        'results_en': 'The detect→alert→work-order→handle→resolve loop runs automatically on site.',
        'products': ['datacognis', 'agenticorcha'],
        'case_type': 'verified',
        'business_goal': '事故从事后追责变成事前预警',
        'business_goal_en': 'Turn post-incident accountability into pre-incident warning',
        'company_size': '科研院所',
        'business_tags': ['建筑', '安全', '自运行'],
        'workflow_before': '人工巡检，隐患靠肉眼，事故发生后追责。',
        'workflow_before_en': 'Manual inspection; hazards found by eye; accountability after the fact.',
        'workflow_after': 'AI 视觉自动识别隐患，自动告警派单，闭环处置消警。',
        'workflow_after_en': 'AI vision detects hazards, auto-alerts and dispatches, and the loop closes.',
        'automation_steps': ['工地数据接入', 'AI 视觉安全识别', '风险决策', '自动告警/派单/处置'],
        'automation_steps_en': ['Ingest site data', 'AI visual safety detection', 'Risk decisions', 'Auto alert/dispatch/handle'],
        'human_role': '安全负责人确认关键告警、监督处置闭环。',
        'human_role_en': 'Safety leads confirm critical alerts and supervise the handling loop.',
        'metrics': [{'label': '事故响应', 'value': '事后→事前'}],
        'testimonial': '事故从事后追责变成事前预警。',
        'testimonial_en': 'From post-incident accountability to pre-incident warning.',
        'testimonial_author': '某建筑科学研究院',
        'display_order': 2,
        'featured': True,
    },
    {
        'slug': 'social-app-auto-ops',
        'title': '多个智能体自运营，减少运营管理人员',
        'title_en': 'Multiple agents self-operate, reducing ops headcount',
        'company': '湖南某互联网企业',
        'company_en': 'An internet company in Hunan',
        'industry': '商务社交',
        'industry_en': 'Business social',
        'description': '奥察智能体平台构建多个智能体，服务燃冰 APP 的自运营体系。',
        'description_en': 'AgenticOrcha builds multiple agents that serve the self-operating system of the Ranbing app.',
        'challenge': '运营靠人堆，人员多、成本高。',
        'challenge_en': 'Operations relied on a large team; high headcount and cost.',
        'solution': '社交运营数据 → 运营认知 → 运营决策 → 多个智能体（内容/客服/增长/风控）自动执行。',
        'solution_en': 'Social operations data becomes cognition, decisions, and automatic execution by multiple agents (content, service, growth, risk).',
        'results': '自运营体系落地，大幅减少运营管理人员。',
        'results_en': 'A self-operating system is in place, sharply reducing ops headcount.',
        'products': ['agenticorcha'],
        'case_type': 'verified',
        'business_goal': '多智能体自运营，减少运营管理人员',
        'business_goal_en': 'Self-operating via multiple agents, reducing ops headcount',
        'company_size': '互联网企业',
        'business_tags': ['商务社交', '自运营', '多智能体'],
        'workflow_before': '内容、客服、增长、风控靠人工运营，人员多、成本高。',
        'workflow_before_en': 'Content, service, growth and risk relied on manual operations; large team and high cost.',
        'workflow_after': '多智能体自动执行运营，减少人工介入。',
        'workflow_after_en': 'Multiple agents execute operations automatically, reducing manual intervention.',
        'automation_steps': ['运营数据接入', '生成运营认知', '运营决策', '多智能体自动执行'],
        'automation_steps_en': ['Ingest ops data', 'Derive ops cognition', 'Ops decisions', 'Agents execute automatically'],
        'human_role': '运营负责人设定策略、审核关键动作。',
        'human_role_en': 'Ops leads set strategy and review critical actions.',
        'metrics': [{'label': '运营管理人员', 'value': '大幅减少'}],
        'testimonial': '自运营体系落地，运营从靠人堆变成靠智能体。',
        'testimonial_en': 'A self-operating system replaces a large ops team with agents.',
        'testimonial_author': '湖南某互联网企业',
        'display_order': 3,
        'featured': False,
    },
    {
        'slug': 'smart-farm-aquaculture',
        'title': '数据治理 + 自运行，降本增效',
        'title_en': 'Data governance + self-running: lower cost, higher efficiency',
        'company': '广东某农牧集团',
        'company_en': 'An agriculture group in Guangdong',
        'industry': '养殖',
        'industry_en': 'Farming',
        'description': '柯西数据平台做数据治理与业务指标化，奥察智能体平台驱动养殖自运行。',
        'description_en': 'DataCognis governs data and builds business metrics; AgenticOrcha drives self-running operations.',
        'challenge': '养殖数据分散、管理靠人线上操作，成本高。',
        'challenge_en': 'Farming data is scattered and operations rely on manual online work, driving up cost.',
        'solution': '数据治理 → 业务指标化 → 指标驱动决策 → 多智能体 + 自动化工作流。',
        'solution_en': 'Data governance → business metrics → metric-driven decisions → multiple agents and automated workflows.',
        'results': '降低行业成本、减少管理人员线上操作，降本增效。',
        'results_en': 'Lower industry cost and reduce manual online operations; cost down, efficiency up.',
        'products': ['datacognis', 'agenticorcha'],
        'case_type': 'verified',
        'business_goal': '数据治理 + 自运行，降本增效',
        'business_goal_en': 'Data governance + self-running: lower cost, higher efficiency',
        'company_size': '农牧集团',
        'business_tags': ['养殖', '自运行', '降本增效'],
        'workflow_before': '数据分散在多个系统，管理靠人线上操作，成本高。',
        'workflow_before_en': 'Data scattered across systems; management relies on manual online work.',
        'workflow_after': '数据治理指标化，多智能体 + 自动化工作流替代人工线上操作。',
        'workflow_after_en': 'Data is governed into metrics; agents and workflows replace manual online work.',
        'automation_steps': ['数据治理', '业务指标化', '指标驱动决策', '多智能体 + 自动化工作流'],
        'automation_steps_en': ['Data governance', 'Business metrics', 'Metric-driven decisions', 'Agents + automated workflows'],
        'human_role': '管理人员审核关键决策、处理例外。',
        'human_role_en': 'Managers review critical decisions and handle exceptions.',
        'metrics': [{'label': '行业成本', 'value': '显著降低'}],
        'testimonial': '数据治理 + 自运行，降本增效。',
        'testimonial_en': 'Data governance + self-running brings lower cost and higher efficiency.',
        'testimonial_author': '广东某农牧集团',
        'display_order': 4,
        'featured': False,
    },
    {
        'slug': 'medical-pathology-ai',
        'title': '病理切片分析辅助诊断，提升医生效率',
        'title_en': 'Pathology slide analysis assists diagnosis, boosting doctor efficiency',
        'company': '深圳某检测机构',
        'company_en': 'A testing institution in Shenzhen',
        'industry': '医疗',
        'industry_en': 'Healthcare',
        'description': '柯西数据平台沉淀医疗大数据，奥察智能体平台做病理切片分析与诊断建议。',
        'description_en': 'DataCognis accumulates healthcare big data; AgenticOrcha performs pathology slide analysis and diagnostic suggestions.',
        'challenge': '病理切片初筛繁重，医生诊断效率低。',
        'challenge_en': 'Pathology slide screening is heavy and doctors diagnose slowly.',
        'solution': '数据治理 → 医疗大数据 → 诊断决策 → 多智能体（切片分析 + 诊断建议）。',
        'solution_en': 'Data governance → healthcare big data → diagnostic decisions → multiple agents (slide analysis + diagnostic suggestions).',
        'results': '大幅提升医生诊断效率，把医生从繁重初筛中解放。',
        'results_en': 'Sharply improves diagnosis efficiency, freeing doctors from heavy screening.',
        'products': ['datacognis', 'agenticorcha'],
        'case_type': 'verified',
        'business_goal': '病理切片分析辅助诊断，提升医生效率',
        'business_goal_en': 'Pathology slide analysis assists diagnosis, boosting doctor efficiency',
        'company_size': '检测机构',
        'business_tags': ['医疗', '辅助诊断', '多智能体'],
        'workflow_before': '病理切片人工初筛，医生逐张看片。',
        'workflow_before_en': 'Pathology slides are screened manually; doctors review slide by slide.',
        'workflow_after': 'AI 多智能体自动切片分析、生成诊断建议，医生审核。',
        'workflow_after_en': 'AI agents analyze slides and generate suggestions; doctors review.',
        'automation_steps': ['医疗数据治理', '医疗大数据沉淀', '诊断决策', '切片分析 + 诊断建议'],
        'automation_steps_en': ['Healthcare data governance', 'Big data accumulation', 'Diagnostic decisions', 'Slide analysis + suggestions'],
        'human_role': '医生审核诊断建议、做最终诊断决策。',
        'human_role_en': 'Doctors review suggestions and make the final diagnosis.',
        'metrics': [{'label': '诊断效率', 'value': '大幅提升'}],
        'testimonial': '把医生从繁重初筛中解放，专注最终诊断。',
        'testimonial_en': 'Free doctors from heavy screening to focus on the final diagnosis.',
        'testimonial_author': '深圳某检测机构',
        'display_order': 5,
        'featured': False,
    },
    {
        'slug': 'gov-environmental-monitoring',
        'title': '环境监管从人工巡查，变成事前预警',
        'title_en': 'Environmental supervision shifts from manual inspection to early warning',
        'company': '某市生态环境局',
        'company_en': 'A municipal ecology and environment bureau',
        'industry': '环保',
        'industry_en': 'Environmental protection',
        'description': '柯西数据平台整合环境监测数据，奥察智能体平台驱动环境监管自运行。',
        'description_en': 'DataCognis consolidates environmental monitoring data; AgenticOrcha drives self-running supervision.',
        'challenge': '监测数据分散在多个系统，污染事件靠人工巡查发现，往往事后追责。',
        'challenge_en': 'Monitoring data is scattered across systems; pollution incidents are found by manual inspection and usually reviewed only after the fact.',
        'solution': '环境监测数据（水质/大气/污染源/卫星/传感器）→ 柯西数据平台环境认知 → 智策运营大脑预警决策 → 奥察多智能体自动告警、派单、处置。',
        'solution_en': 'Environmental data (water, air, pollution sources, satellite, sensors) becomes cognition (DataCognis), warning decisions (DecisionOps) and autonomous alert, dispatch and handling (AgenticOrcha).',
        'results': '污染事件从事后追责变成事前预警，监管响应大幅提速。',
        'results_en': 'Pollution incidents shift from post-hoc accountability to early warning; supervision response speeds up sharply.',
        'products': ['datacognis', 'agenticorcha'],
        'case_type': 'verified',
        'business_goal': '环境监管从人工巡查变成事前预警',
        'business_goal_en': 'Environmental supervision shifts from manual inspection to early warning',
        'company_size': '政府部门',
        'business_tags': ['环保', '政府', '事前预警'],
        'workflow_before': '监测数据分散在多个系统，污染事件靠人工巡查和群众举报发现，事后才处置追责。',
        'workflow_before_en': 'Monitoring data scattered across systems; incidents found by manual inspection and public reports, handled only after the fact.',
        'workflow_after': '系统汇总环境监测数据，AI 识别污染趋势并预警，负责人确认后自动派单处置、追踪消警。',
        'workflow_after_en': 'The system consolidates monitoring data, AI detects pollution trends and warns, approvers confirm, and dispatch/handling/closure run automatically.',
        'automation_steps': ['环境监测数据接入', '环境认知与趋势分析', '预警决策', '自动告警/派单/处置'],
        'automation_steps_en': ['Ingest environmental data', 'Cognition and trend analysis', 'Warning decisions', 'Auto alert/dispatch/handle'],
        'human_role': '环保执法人员确认预警、审批关键处置、监督消警闭环。',
        'human_role_en': 'Enforcement officers confirm warnings, approve critical handling and supervise closure.',
        'metrics': [{'label': '污染响应', 'value': '事后→事前'}],
        'testimonial': '环境监管从人工巡查变成事前预警。',
        'testimonial_en': 'Environmental supervision shifts from manual inspection to early warning.',
        'testimonial_author': '某市生态环境局',
        'display_order': 6,
        'featured': False,
    },
]


class Command(BaseCommand):
    help = 'Seed 6 customer cases (隐去客户名)。默认只写这 6 条，不删任何东西。'

    def add_arguments(self, parser):
        parser.add_argument(
            '--purge-demo', action='store_true',
            help='删除所有 case_type=demo 的案例（不可恢复）',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='只报告将要做什么，不写库',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        now = timezone.now()

        if options['purge_demo']:
            demo_qs = CaseStudy.objects.filter(case_type='demo')
            if dry_run:
                self.stdout.write(f'[dry-run] 将删除 {demo_qs.count()} 条 demo 案例')
            else:
                deleted, _ = demo_qs.delete()
                self.stdout.write(f'已删除 {deleted} 条 demo 案例')
        else:
            self.stdout.write('未加 --purge-demo：跳过删除 demo 案例')

        created = 0
        updated = 0
        for case in CASES:
            slug = case['slug']
            # 不能直接 pop：CASES 是模块级数据，同进程里二次调用会 KeyError。
            defaults = {k: v for k, v in case.items() if k != 'slug'}
            defaults['status'] = PublicationStatus.PUBLISHED
            defaults['published_at'] = now
            if dry_run:
                if CaseStudy.objects.filter(slug=slug).exists():
                    updated += 1
                else:
                    created += 1
                continue
            _, made = CaseStudy.objects.update_or_create(slug=slug, defaults=defaults)
            if made:
                created += 1
            else:
                updated += 1

        prefix = '[dry-run] ' if dry_run else ''
        self.stdout.write(self.style.SUCCESS(
            f'{prefix}created {created}, updated {updated} cases.'
        ))
