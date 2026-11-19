"""Source evidence only; quantities and the existing red review flag are untouched."""
from collections import defaultdict


def is_new_or_changed(item):
    return item["status"] == "no_match" and "NO_REUSABLE_ADJUSTMENT" not in item["reason_codes"]


def line_identity(line):
    return {"line_id": str(line.id), "source_line_key": line.source_line_key,
            "source_signature": line.source_signature}


def review_groups(preview, lines):
    by_id = {line.id: line for line in lines}
    groups = defaultdict(list)
    for item in preview["lines"]:
        if is_new_or_changed(item):
            line = by_id[item["current_line_id"]]
            groups[line.source_menu_dish_id].append(line)
    return list(groups.values())


def same_review_set(reviews, groups, sheet, previous_sheet_id):
    """Repeated mark-only recording must not reset already checked dishes."""
    if not groups or len(reviews) != len(groups):
        return False
    by_dish = {group[0].source_menu_dish_id: group for group in groups}
    if len(by_dish) != len(groups) or {review.source_menu_dish_id for review in reviews} != set(by_dish):
        return False
    by_id = {str(line.id): line for group in groups for line in group}
    for review in reviews:
        group = by_dish.get(review.source_menu_dish_id)
        if (group is None or review.status not in {"pending", "checked"}
                or review.previous_sheet_id != previous_sheet_id
                or not matches_review(review, sheet, by_id)):
            return False
        if sorted(review.line_identities, key=lambda item:item["line_id"]) != sorted(
                (line_identity(line) for line in group), key=lambda item:item["line_id"]):
            return False
    return True


def matches_review(review, sheet, by_id):
    if review.sheet_id != sheet.id or review.source_fingerprint != sheet.source_fingerprint or review.sheet_revision != sheet.revision or review.reuse_lock_version > sheet.lock_version:
        return False
    if not review.line_identities:
        return False
    for saved in review.line_identities:
        line = by_id.get(saved.get("line_id"))
        if line is None or line_identity(line) != saved:
            return False
        if any(getattr(line, key) != getattr(review, key) for key in (
            "source_menu_id", "requirement_date", "source_meal_type_id", "source_menu_dish_id", "source_dish_id"
        )):
            return False
    return True
