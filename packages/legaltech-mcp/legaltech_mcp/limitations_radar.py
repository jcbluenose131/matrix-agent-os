# -*- coding: utf-8 -*-
"""
LegalTech Taiwan v2.0 - 時效與除斥期間雷達 (Limitations & Preclusion Radar)
專為執業律師設計，杜絕案件逾期致敗訴之致命疏漏：
1. 全法典時效與除斥期間庫（民法、商法、勞動、票據、刑事）
2. 關鍵日期自動計算罹於時效倒數日與緊急預警（<30天/已逾期）
3. 中斷時效法定程序指引（催告後6個月內起訴、聲請支付命令、聲請調解）
"""

import os
import sys
from datetime import datetime, date, timedelta
from typing import Dict, List, Any, Optional

class LimitationsRadar:
    """時效與除斥期間排查雷達"""

    # 台灣各類法律關鍵時效與除斥期間規則庫
    RULES = [
        {
            "id": "labor_dismissal_preclusion",
            "category": "labor",
            "name": "勞基法第 14 條第 2 項勞工終止契約除斥期間",
            "article": "勞動基準法第 14 條第 2 項",
            "nature": "除斥期間 (不得中斷或延長)",
            "duration_days": 30,
            "trigger_event": "知悉雇主有同條第1項第1款、第6款情事之日起算",
            "consequence": "逾期即喪失終止勞動契約並請求資遣費之法定權利",
            "interruption_steps": ["不可中斷！必須在30日內以存證信函向雇主為終止意思表示，或向勞工局申請勞資爭議調解以固定知悉時點。"]
        },
        {
            "id": "defect_notification_preclusion",
            "category": "contract",
            "name": "民法第 365 條買賣物之瑕疵擔保解除權/減少價金除斥期間",
            "article": "民法第 365 條第 1 項",
            "nature": "除斥期間",
            "duration_days": 180, # 6 個月
            "trigger_event": "買受人依第 356 條規定通知瑕疵後起算",
            "consequence": "逾 6 個月不行使，或物之交付後逾 5 年者，解除權或請求權消滅",
            "interruption_steps": ["除斥期間不得中斷！買受人應於通知後6個月內正式行使解除契約或請求減少價金之意思表示或提起訴訟。"]
        },
        {
            "id": "tort_short_limitations",
            "category": "tort",
            "name": "民法第 197 條侵權行為損害賠償消滅時效",
            "article": "民法第 197 條第 1 項",
            "nature": "消滅時效",
            "duration_days": 730, # 2 年
            "trigger_event": "請求權人知有損害及賠償義務人時起算",
            "consequence": "時效完成後，債務人得拒絕給付 (消滅時效抗辯)",
            "interruption_steps": [
                "民法第 129 條中斷事由：請求、承認、起訴。",
                "【重要】依民法第 130 條，發出存證信函『請求』後，必須於 6 個月內起訴，否則時效視為不中斷！",
                "得聲請支付命令、聲請調解或提請和解以中斷時效。"
            ]
        },
        {
            "id": "general_contract_limitations",
            "category": "contract",
            "name": "民法第 125 條一般契約請求權普通消滅時效",
            "article": "民法第 125 條本文",
            "nature": "消滅時效",
            "duration_days": 5475, # 15 年
            "trigger_event": "請求權可行使時起算 (如履行期屆至之日)",
            "consequence": "時效完成後，債務人得行使抗辯權拒絕給付",
            "interruption_steps": ["依民法第 129 條以起訴、請求或承認中斷時效；催告後6個月內起訴。"]
        },
        {
            "id": "merchant_goods_short_limitations",
            "category": "contract",
            "name": "民法第 127 條短期消滅時效 (承攬報酬/商人貨款/代墊款)",
            "article": "民法第 127 條第 2 款、第 8 款",
            "nature": "消滅時效",
            "duration_days": 730, # 2 年
            "trigger_event": "各款請求權可行使時起算 (如完工驗收日、商品交付日)",
            "consequence": "2年不行使即罹於消滅時效",
            "interruption_steps": ["儘速發出催告函並於6個月內聲請發支付命令或向法院起訴。"]
        },
        {
            "id": "negotiable_promissory_note",
            "category": "commercial",
            "name": "票據法第 22 條本票對發票人追索時效",
            "article": "票據法第 22 條第 1 項",
            "nature": "消滅時效",
            "duration_days": 1095, # 3 年
            "trigger_event": "本票到期日起算；未載到期日者自發票日起算",
            "consequence": "3年不行使，對本票發票人之追索權消滅",
            "interruption_steps": ["儘速依非訟事件法第 194 條聲請本票裁定強制執行以中斷時效。"]
        },
        {
            "id": "negotiable_check_limitations",
            "category": "commercial",
            "name": "票據法第 22 條支票對發票人追索時效",
            "article": "票據法第 22 條第 1 項",
            "nature": "消滅時效",
            "duration_days": 365, # 1 年
            "trigger_event": "支票發票日起算",
            "consequence": "1年不行使，對支票發票人追索權消滅",
            "interruption_steps": ["聲請發支付命令或起訴。"]
        },
        {
            "id": "criminal_complaint_preclusion",
            "category": "criminal",
            "name": "刑事訴訟法第 237 條告訴乃論罪告訴期間",
            "article": "刑事訴訟法第 237 條第 1 項",
            "nature": "告訴期間 (法定期限)",
            "duration_days": 180, # 6 個月
            "trigger_event": "得為告訴之人，知悉犯人之時起算",
            "consequence": "逾 6 個月即不得告訴，檢察官應為不起訴處分或法院判決不受理",
            "interruption_steps": ["不可中斷！必須在知悉犯人6個月內向檢察署或警察局遞送正式刑事告訴狀。"]
        }
    ]

    def check_limitations(
        self,
        category: str,
        start_date_str: str,
        reference_date_str: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        排查特定案件類型的時效與除斥狀態
        :param category: 案件類型 (labor, contract, patent, criminal 等)
        :param start_date_str: 起算基準日 (YYYY-MM-DD)，如知悉日、違約日、事件日
        :param reference_date_str: 查驗基準日 (預設今天)
        """
        try:
            start_date = datetime.strptime(start_date_str, "%Y-%m-%d").date()
        except ValueError:
            return {"status": "error", "message": f"日期格式錯誤: {start_date_str}，應為 YYYY-MM-DD"}

        ref_date = datetime.strptime(reference_date_str, "%Y-%m-%d").date() if reference_date_str else date.today()

        # 篩選相關法規
        matched_rules = []
        for r in self.RULES:
            if category in ("all", r["category"]) or (category == "patent" and r["category"] in ("tort", "contract")):
                matched_rules.append(r)

        if not matched_rules:
            matched_rules = [r for r in self.RULES if r["category"] == "contract"]

        evaluations = []
        critical_alerts = []

        for r in matched_rules:
            expiry_date = start_date + timedelta(days=r["duration_days"])
            days_left = (expiry_date - ref_date).days

            if days_left < 0:
                status = "EXPIRED" # 已逾期
                status_desc = f"🚨 已逾期 {abs(days_left)} 天！已罹於時效或喪失權利"
                urgency = "CRITICAL"
                critical_alerts.append(f"【嚴重警示】{r['name']} 已經逾期 {abs(days_left)} 天！對造極可能提出時效/除斥抗辯！")
            elif days_left <= 30:
                status = "URGENT" # 30天內緊急件
                status_desc = f"⚠️ 緊急警告！僅剩 {days_left} 天即屆滿！"
                urgency = "HIGH"
                critical_alerts.append(f"【急迫排查】{r['name']} 僅剩 {days_left} 天！必須立即採取中斷或保全手段！")
            elif days_left <= 90:
                status = "WARNING"
                status_desc = f"注意：剩餘 {days_left} 天"
                urgency = "MEDIUM"
            else:
                status = "SAFE"
                status_desc = f"安全：剩餘 {days_left} 天"
                urgency = "LOW"

            evaluations.append({
                "rule_name": r["name"],
                "article": r["article"],
                "nature": r["nature"],
                "start_date": str(start_date),
                "expiry_date": str(expiry_date),
                "days_left": days_left,
                "status": status,
                "status_desc": status_desc,
                "urgency": urgency,
                "trigger_event": r["trigger_event"],
                "consequence": r["consequence"],
                "interruption_steps": r["interruption_steps"]
            })

        return {
            "status": "success",
            "category": category,
            "start_date": str(start_date),
            "reference_date": str(ref_date),
            "evaluations": evaluations,
            "critical_alerts": critical_alerts,
            "attorney_action_guide": (
                "執業律師注意事項：\n"
                "1. 除斥期間為不變期間，法官應依職權調查，無中斷制度。\n"
                "2. 消滅時效抗辯需由對造主動行使，但我造若知已罹於時效，應轉化訴訟標的 (如債務不履行請求權替換侵權行為)。\n"
                "3. 催告 (存證信函) 僅為準法律行為，若未於催告後 6 個月內起訴或聲請調解/支付命令，時效視為不中斷 (民法 130 條)。"
            )
        }

limitations_radar = LimitationsRadar()
