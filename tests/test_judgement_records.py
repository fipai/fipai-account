"""判断留痕的落库契约测试（Account）。

验六件事：

1. **指纹算法与其它产品一致** —— 同一份判据，各产品必须算出同一个 sha256。
   两套算法并存时 ``sha256:`` 这个前缀就意味着两件事，跨产品再也对不上。
2. **judgement 文档九项齐**，四件套（basis/candidates/tradeoffs/confidence）
   的键**始终在** —— 省略键与给 null 是两种口径。
3. **索引列是文档的投影**（契约层 judgement-record.schema.json 的
   ``x-fip-consistency`` 七条规则）—— 同一件事记两遍必然分叉。
4. **精度不变量** —— 文档声称的时刻与分数不得比它落进去的列更细。
5. **规则集与埋点一一对应** —— 未登记的判定点不写库；登记了却没人调用的
   规则集是「假装有这条规则」。
6. **写库失败不掀桌** —— 判定已经做完了，写不进去的是「记录」不是「结果」。
"""
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from audit.judgement import (
    canonical,
    candidate,
    fingerprint_of,
    record_decision,
    tradeoff,
)
from audit.judgement_rules import RULESETS, resolve_ruleset
from audit.models import Judgement

BASE_DIR = Path(__file__).resolve().parent.parent

#: 跨产品指纹锁 —— 与 AgenticOrcha / DecisionOps 用同一份载荷。
#: 任何一边改了规范化算法，这个断言立刻炸。
CROSS_PRODUCT_PAYLOAD = {
    "algorithm": "similarity_with_trigger_weight",
    "threshold": 65.0,
    "trigger_exact_hit_floor": 65,
    "llm_disambiguation": {"enabled": True, "baseline": 30},
}
CROSS_PRODUCT_FINGERPRINT = (
    "sha256:ba0ba2805c19b23b16267e127e25e25866800879081f7f3ca27c98a5ad18eb1a"
)


def _fraction_digits(text: str) -> int:
    """ISO 时刻串里的小数位数（没有小数点就是 0 位）。"""
    if '.' not in text:
        return 0
    digits = ''
    for ch in text.split('.', 1)[1]:
        if not ch.isdigit():
            break
        digits += ch
    return len(digits)


class FingerprintTests(TestCase):
    """指纹算法 —— 与其它产品共用一套规范化。"""

    def test_与其它产品算出同一个指纹(self):
        self.assertEqual(
            fingerprint_of(CROSS_PRODUCT_PAYLOAD),
            CROSS_PRODUCT_FINGERPRINT,
            '指纹与其它产品不一致 —— 规范化算法分叉了',
        )

    def test_键序无关_数字归一_非ASCII不转义(self):
        self.assertEqual(
            fingerprint_of({'b': 1, 'a': 2}),
            fingerprint_of({'a': 2, 'b': 1}),
        )
        self.assertEqual(canonical({'x': 65.0}), canonical({'x': 65}))
        self.assertEqual(canonical({'x': '预算'}), '{"x":"预算"}')

    def test_规则指纹绑定规则集与分支(self):
        """rule_ref 必须能说清「按哪套规则、走的哪条分支」。"""
        ruleset = resolve_ruleset('sms_daily_limit')
        expected = f'{fingerprint_of(ruleset)}#sms_daily_limit/REJECT_DAILY_LIMIT'

        with self.captureOnCommitCallbacks(execute=True):
            judgement_id = record_decision(
                point='sms_daily_limit',
                branch='REJECT_DAILY_LIMIT',
                subject_type='sms_phone',
                subject_id='138****0000',
                summary='当日发送次数已用完',
                rejected_reason='当日发送次数已达上限',
            )

        row = Judgement.objects.get(pk=judgement_id)
        self.assertEqual(row.basis_rule_ref, expected)
        self.assertEqual(row.judgement['basis']['rule_ref'], expected)


class JudgementDocumentTests(TestCase):
    """文档九项齐、四件套键始终在。"""

    def _record(self, **overrides):
        kwargs = dict(
            point='sms_daily_limit',
            branch='ALLOW',
            subject_type='sms_phone',
            subject_id='138****0000',
            summary='当日发送计数 1/30',
        )
        kwargs.update(overrides)
        with self.captureOnCommitCallbacks(execute=True):
            judgement_id = record_decision(**kwargs)
        return Judgement.objects.get(pk=judgement_id)

    def test_九项齐(self):
        row = self._record()
        doc = row.judgement
        for key in (
            'judgement_id', 'produced_by', 'produced_at', 'basis',
            'candidates', 'tradeoffs', 'confidence', 'outcome', 'simulation',
        ):
            self.assertIn(key, doc, f'judgement 文档缺 {key}')

    def test_四件套的键始终在(self):
        """键在而值为空 与 省略键 是两种口径 —— 各写各的必然分叉。"""
        row = self._record(candidates=[], tradeoffs=[])
        doc = row.judgement
        self.assertEqual(doc['candidates'], [], '候选池为 0 必须显式空数组')
        self.assertEqual(doc['tradeoffs'], [], '没有互斥取舍必须显式空数组')
        self.assertIn('candidates', doc)
        self.assertIn('tradeoffs', doc)
        self.assertIn('rule_ref', doc['basis'])
        self.assertIn('input_refs', doc['basis'])
        self.assertIsNone(doc['outcome']['selected_candidate_id'])

    def test_置信度恒为1(self):
        """confidence 恒 1.0 —— 说的是「已拍定」，不是「正确」。"""
        row = self._record()
        self.assertEqual(row.judgement['confidence'], {'scale': '0-1', 'score': 1.0})

    def test_人工判定没有规则指纹但键在(self):
        row = self._record(basis_method='manual')
        self.assertIsNone(row.judgement['basis']['rule_ref'])
        self.assertIsNone(row.basis_rule_ref)

    def test_多个选中项时不指一个胜者(self):
        row = self._record(candidates=[
            candidate('a', 'A', selected=True),
            candidate('b', 'B', selected=True),
        ])
        self.assertIsNone(
            row.judgement['outcome']['selected_candidate_id'],
            '多选时不能随便指一个当胜者',
        )

    def test_模拟位始终在(self):
        """simulation.is_mock 是必填位 —— 不能靠事后翻配置才知道。"""
        row = self._record()
        self.assertIn('is_mock', row.judgement['simulation'])
        self.assertFalse(row.judgement['simulation']['is_mock'])


class ProjectionConsistencyTests(TestCase):
    """索引列是文档的投影（契约层 x-fip-consistency）。"""

    def setUp(self):
        self.tenant = None
        with self.captureOnCommitCallbacks(execute=True):
            self.judgement_id = record_decision(
                point='sms_daily_limit',
                branch='ALLOW',
                subject_type='sms_phone',
                subject_id='138****0000',
                summary='当日发送计数 1/30',
                candidates=[candidate('a', 'A', selected=True)],
                tradeoffs=[tradeoff('d', 'p', [], 'r')],
                action_ref='sms:1',
                action_type='auth.send_code',
            )
        self.row = Judgement.objects.get(pk=self.judgement_id)

    def test_id等于文档的judgement_id(self):
        self.assertEqual(str(self.row.id), self.row.judgement['judgement_id'])

    def test_basis_method等于文档的method(self):
        self.assertEqual(self.row.basis_method, self.row.judgement['basis']['method'])

    def test_confidence_score等于文档的score(self):
        self.assertEqual(
            self.row.confidence_score,
            Decimal(str(self.row.judgement['confidence']['score'])),
        )

    def test_simulation_is_mock等于文档的is_mock(self):
        self.assertEqual(
            bool(self.row.simulation_is_mock),
            bool(self.row.judgement['simulation']['is_mock']),
        )

    def test_produced_at与文档是同一时刻(self):
        doc_moment = datetime.fromisoformat(self.row.judgement['produced_at'])
        self.assertEqual(self.row.produced_at, doc_moment)

    def test_租户两列与文档一致(self):
        """Account 是 tenant_uuid 的源头 —— 两列都有值，不需要换算。"""
        from tenants.models import Tenant
        tenant = Tenant.objects.create(name='判定租户', slug='judgement-tenant')
        with self.captureOnCommitCallbacks(execute=True):
            judgement_id = record_decision(
                point='sms_daily_limit',
                branch='ALLOW',
                subject_type='sms_phone',
                subject_id='138****0000',
                summary='当日发送计数 1/30',
                tenant=tenant,
            )
        row = Judgement.objects.get(pk=judgement_id)
        self.assertEqual(row.tenant_id, tenant.id)
        self.assertEqual(str(row.tenant_uuid), str(tenant.tenant_uuid))


class PrecisionInvariantTests(TestCase):
    """★ 精度不变量：文档声称的精度不得高于它落进去的列。

    文档里写的时刻、列里存不下的位数，是一句谎。
    """

    def test_时刻小数位不超过微秒(self):
        """produced_at 列是 PostgreSQL timestamptz —— 只存到微秒。"""
        with self.captureOnCommitCallbacks(execute=True):
            judgement_id = record_decision(
                point='sms_daily_limit',
                branch='ALLOW',
                subject_type='sms_phone',
                subject_id='138****0000',
                summary='当日发送计数 1/30',
            )
        row = Judgement.objects.get(pk=judgement_id)
        digits = _fraction_digits(row.judgement['produced_at'])
        self.assertLessEqual(
            digits, 6,
            f'文档里的时刻带 {digits} 位小数，列只存到微秒（6 位）—— 落库时被截的就是两个不同的时刻',
        )

    def test_置信度小数位不超过列宽(self):
        """confidence_score 列是 numeric(4,3)。"""
        with self.captureOnCommitCallbacks(execute=True):
            judgement_id = record_decision(
                point='sms_daily_limit',
                branch='ALLOW',
                subject_type='sms_phone',
                subject_id='138****0000',
                summary='当日发送计数 1/30',
            )
        row = Judgement.objects.get(pk=judgement_id)
        score = row.judgement['confidence']['score']
        digits = len(str(score).split('.')[1]) if '.' in str(score) else 0
        self.assertLessEqual(digits, 3, '文档里的置信度比 numeric(4,3) 还细')


class RulesetCoverageTests(TestCase):
    """规则集与埋点一一对应。"""

    @staticmethod
    def _instrumented_points():
        """扫源码里所有 ``point='...'`` 的埋点位置。"""
        found = {}
        for path in BASE_DIR.rglob('*.py'):
            parts = path.relative_to(BASE_DIR).parts
            if parts[0] in ('tests', 'venv', 'migrations') or 'migrations' in parts:
                continue
            text = path.read_text(encoding='utf-8', errors='ignore')
            for match in re.finditer(r"point='([a-z_]+)'", text):
                found.setdefault(match.group(1), set()).add(str(path.relative_to(BASE_DIR)))
        return found

    def test_每个规则集都有埋点(self):
        instrumented = self._instrumented_points()
        missing = [p for p in RULESETS if p not in instrumented]
        self.assertEqual(
            missing, [],
            f'规则集登记了却没有任何调用点：{missing} —— 那是一条假装存在的规则',
        )

    def test_没有未登记的埋点(self):
        """未登记的判定点不写库 —— 拿临时规则集凑出来的指纹比没有指纹更糟。"""
        instrumented = self._instrumented_points()
        unregistered = [p for p in instrumented if p not in RULESETS]
        self.assertEqual(
            unregistered, [],
            f'埋点用了未登记的判定点：{unregistered} —— 这些留痕会被直接丢弃',
        )

    def test_未登记的判定点不写库(self):
        with self.captureOnCommitCallbacks(execute=True):
            judgement_id = record_decision(
                point='not_registered_point',
                branch='ALLOW',
                subject_type='x',
                subject_id='1',
                summary='不该被写下来',
            )
        self.assertIsNone(judgement_id)
        self.assertEqual(Judgement.objects.count(), 0)

    def test_规则集描述的窗口与代码一致(self):
        """规则集描述的是**代码现在怎么判**，不是代码应该怎么判。

        SMS 日限的窗口起算点是 ``timezone.now().replace(hour=0)`` ——
        USE_TZ=True 下那是 **UTC 零点**（东八区 08:00），不是本地零点。
        描述写成「东八区自然日」就是一句谎：指纹证明不了任何东西。
        """
        ruleset = resolve_ruleset('sms_daily_limit')
        self.assertIn('UTC', ruleset['window'])

        view_source = (BASE_DIR / 'accounts' / 'views.py').read_text(encoding='utf-8')
        self.assertIn(
            'timezone.now().replace(hour=0',
            view_source,
            '实现变了但规则集描述没跟着改 —— 指纹就证明不了「哪份规则生效过」',
        )


class WriteFailureIsolationTests(TestCase):
    """写库失败不掀桌 —— 主业务不能因为「记不下来」而失败。"""

    def test_记录失败时主业务照常返回(self):
        from accounts.models import SMSCode
        from rest_framework.test import APIClient

        client = APIClient()
        client.raise_request_exception = False

        with mock.patch('accounts.views.get_sms_client') as mock_client:
            mock_client.return_value.send_code.return_value = {'code': 0, 'message': 'success'}
            with mock.patch.object(
                Judgement.objects, 'create', side_effect=RuntimeError('db down'),
            ):
                with self.captureOnCommitCallbacks(execute=True):
                    resp = client.post('/api/auth/send-code/', {
                        'phone': '13800002222',
                        'purpose': 'register',
                    }, format='json')

        self.assertEqual(
            resp.status_code, 200,
            '留痕写不进去就把发码接口搞挂了 —— 记的是「记录」，不是「结果」',
        )
        self.assertEqual(SMSCode.objects.filter(phone='13800002222').count(), 1)
