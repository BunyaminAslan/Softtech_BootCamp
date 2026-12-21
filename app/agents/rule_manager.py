"""Kural yönetimi ve yeniden kategorizasyon (FR-29, `finans kurallar`).

Kural düzenlenir veya silinirse, kalıba uyan işlemler kategorizasyon agent'ının aynı yolundan
(kural → önbellek → LLM) yeniden geçer. LLM emin değilse merchant yine kullanıcıya sorulur.

İki aşamalı kullanım (CLI soruları arada sorar):
    plan = manager.edit_rule(rule_id, "Giyim")   # veya delete_rule(rule_id)
    answers = <plan.questions kullanıcıya sorulur>
    updated = manager.apply(plan, answers)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from app.agents.categorizer import CategorizerAgent, Decision, Question, SampleRow
from app.db.repository import Repository, from_cents
from app.models import Category, CategorySource


class RuleNotFoundError(Exception):
    pass


@dataclass
class RecategorizePlan:
    action: str  # "duzenle" | "sil"
    pattern: str
    decisions: dict[str, Decision] = field(default_factory=dict)
    questions: list[Question] = field(default_factory=list)


class RuleManager:
    def __init__(self, repo: Repository, categorizer: CategorizerAgent) -> None:
        self.repo = repo
        self.categorizer = categorizer

    def edit_rule(self, rule_id: int, category: str) -> RecategorizePlan:
        Category(category)  # geçersiz kategori → ValueError
        rule = self._get(rule_id)
        affected = self._affected_rows(rule["merchant_pattern"])  # değişiklikten ÖNCE
        self.repo.update_rule_category(rule_id, category)
        return self._plan("duzenle", rule["merchant_pattern"], affected)

    def delete_rule(self, rule_id: int) -> RecategorizePlan:
        rule = self._get(rule_id)
        affected = self._affected_rows(rule["merchant_pattern"])
        self.repo.delete_rule(rule_id)
        return self._plan("sil", rule["merchant_pattern"], affected)

    def apply(self, plan: RecategorizePlan, answers: dict[str, str | None] | None = None) -> int:
        """Kararları DB'ye yazar. Cevaplanan sorular yeni kural olur; atlananlar 'Diğer'."""
        answers = answers or {}
        updated = 0
        for merchant, (category, confidence, source) in plan.decisions.items():
            if merchant in answers:
                answer = answers[merchant]
                if answer:
                    self.repo.save_rule(merchant, answer, source="kullanici")
                    category, confidence, source = Category(answer), 1.0, CategorySource.USER
                else:
                    category, confidence, source = Category.OTHER, 0.0, CategorySource.SYSTEM
            updated += self.repo.update_merchant_category(merchant, category.value, confidence, source.value)
        return updated

    # ---------------------------------------------------------------- yardımcılar
    def _get(self, rule_id: int):
        rule = self.repo.get_rule(rule_id)
        if rule is None:
            raise RuleNotFoundError(f"Kural bulunamadı: {rule_id}")
        return rule

    def _affected_rows(self, pattern: str) -> dict[str, list[SampleRow]]:
        rows: dict[str, list[SampleRow]] = {}
        for r in self.repo.transactions_matching(pattern):
            rows.setdefault(r["merchant"], []).append(
                SampleRow(date.fromisoformat(r["txn_date"]), r["raw_description"], from_cents(r["amount_cents"]),
                          r["bank_category"])
            )
        return rows

    def _plan(self, action: str, pattern: str, affected: dict[str, list[SampleRow]]) -> RecategorizePlan:
        decisions, questions = self.categorizer.decide_merchants(affected) if affected else ({}, [])
        return RecategorizePlan(action=action, pattern=pattern, decisions=decisions, questions=questions)
