"""Core data models: Annotation and Document."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, fields, asdict
from typing import Optional


@dataclass
class Annotation:
    """A single annotation span on the document.

    `labels` is a mapping from group_id (e.g. "argument_type") to label_id
    (e.g. "major_premise"). A span may have labels from one, several, or all
    groups defined in the active annotation mode (partial annotation is OK).
    """

    start: int
    end: int
    labels: dict[str, str] = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    note: str = ""
    concept_id: Optional[str] = None  # 綁定概念 ID
    explanation_start: Optional[int] = None
    explanation_end: Optional[int] = None
    broader_concept_id: Optional[str] = None
    # 本程式不認得的欄位（例如他人修改版程式自訂的欄位），原樣保留、存檔時寫回
    extra: dict = field(default_factory=dict)

    def overlaps(self, other: "Annotation") -> bool:
        return not (self.end <= other.start or other.end <= self.start)

    def contains(self, pos: int) -> bool:
        return self.start <= pos < self.end

    def to_dict(self) -> dict:
        data = asdict(self)
        extra = data.pop("extra")
        for k, v in extra.items():
            data.setdefault(k, v)  # 已知欄位優先，不被 extra 覆蓋
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Annotation":
        return cls(
            id=data.get("id", uuid.uuid4().hex[:12]),
            start=int(data["start"]),
            end=int(data["end"]),
            labels=dict(data.get("labels", {})),
            note=data.get("note", ""),
            concept_id=data.get("concept_id"),
            explanation_start=data.get("explanation_start"),
            explanation_end=data.get("explanation_end"),
            broader_concept_id=data.get("broader_concept_id"),
            extra={k: v for k, v in data.items() if k not in _ANNOTATION_KNOWN_KEYS},
        )


# Annotation 自身的欄位名稱（extra 除外），用來分辨 .lexa 中不認得的欄位
_ANNOTATION_KNOWN_KEYS = frozenset(
    f.name for f in fields(Annotation) if f.name != "extra"
)


@dataclass
class Document:
    """In-memory representation of a document being annotated."""

    text: str
    annotations: list[Annotation] = field(default_factory=list)
    schema_id: str = ""
    source_filename: str = ""
    source_meta: dict = field(default_factory=dict)
    concepts: dict[str, str] = field(default_factory=dict)  # 新增：全域概念池 {concept_id: concept_name}
    file_path: Optional[str] = None  # path of the loaded .json or .lexa
    dirty: bool = False
    # .lexa 頂層中本程式不認得的欄位，原樣保留、存檔時寫回
    extra: dict = field(default_factory=dict)

    # ------------------------------------------------------------------
    # Annotation management

    def add_annotation(self, ann: Annotation) -> None:
        self.annotations.append(ann)
        self.dirty = True

    def remove_annotation(self, ann_id: str) -> bool:
        before = len(self.annotations)
        self.annotations = [a for a in self.annotations if a.id != ann_id]
        if len(self.annotations) != before:
            self.dirty = True
            return True
        return False

    def find_annotation(self, ann_id: str) -> Optional[Annotation]:
        for a in self.annotations:
            if a.id == ann_id:
                return a
        return None

    def annotations_at(self, pos: int) -> list[Annotation]:
        """All annotations covering a given character position."""
        return [a for a in self.annotations if a.contains(pos)]

    def annotations_in_range(self, start: int, end: int) -> list[Annotation]:
        return [
            a for a in self.annotations
            if not (a.end <= start or end <= a.start)
        ]

    def annotations_in_range_for_group(
        self, start: int, end: int, group_id: str
    ) -> list[Annotation]:
        return [
            a for a in self.annotations
            if not (a.end <= start or end <= a.start) and group_id in a.labels
        ]

    def sorted_annotations(self) -> list[Annotation]:
        return sorted(self.annotations, key=lambda a: (a.start, a.end))


def detect_same_group_conflicts(
    annotations: list[Annotation],
) -> list[tuple[int, int, str, list[str]]]:
    """掃出同一字元範圍內、同群組卻有多個不同 label 的衝突段。

    回傳 ``[(start, end, group_id, [label_ids])...]``，每筆對應一段不可分割
    的衝突區段。``label_ids`` 依「被加入 seg_labels 的順序」排列，與
    :func:`lexiarbiter.core.io.export_txt` 的「先標註者勝」邏輯一致，讓
    UI 能向使用者解釋實際匯出時哪個 label 會被採用。
    """
    # 收 boundary points（與 export_txt 同套切段邏輯，但這裡只關心衝突）。
    points: set[int] = set()
    for a in annotations:
        points.add(a.start)
        points.add(a.end)
    sorted_points = sorted(points)

    # 掃描線：依起點分桶，逐段維護「涵蓋目前區段」的標註索引。
    # 編輯器每次重繪都會呼叫，不能對每段都掃過全部標註（數千筆時太慢）。
    starts: dict[int, list[int]] = {}
    for idx, a in enumerate(annotations):
        if a.start < a.end:
            starts.setdefault(a.start, []).append(idx)

    out: list[tuple[int, int, str, list[str]]] = []
    active: list[int] = []
    for i in range(len(sorted_points) - 1):
        s, e = sorted_points[i], sorted_points[i + 1]
        if s in starts:
            active.extend(starts[s])
            active.sort()  # 維持原始標註順序，label 先後才與舊行為一致
        # 端點都是 boundary point，end > s 即代表涵蓋整段 [s, e)
        active = [idx for idx in active if annotations[idx].end > s]
        # 每個 group 在此段收集所有看過的 label_id（順序、去重）。
        seen: dict[str, list[str]] = {}
        for idx in active:
            for gid, lid in annotations[idx].labels.items():
                lst = seen.setdefault(gid, [])
                if lid not in lst:
                    lst.append(lid)
        for gid, lids in seen.items():
            if len(lids) > 1:
                out.append((s, e, gid, lids))
    return out
