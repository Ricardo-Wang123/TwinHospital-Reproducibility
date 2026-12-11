"""Compare distinct signed drug names with a physician's required and alternative drugs."""

from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from itertools import product
import re


SCORING_RULE = "lowercase-and-one-of-v1"
OPERATORS = re.compile(r"(\bor\b|\band\b|[()])", re.I)


def name_key(name):
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Expected a nonempty medication name")
    return name.strip().lower()


def agreement(signed, target):
    """Recall, precision and discrepancy category of a signed set against the chosen reference set."""
    missing, extra = target - signed, signed - target
    category = {
        (False, False): "exact",
        (True, False): "omission_only",
        (False, True): "addition_only",
        (True, True): "omission_and_addition",
    }[bool(missing), bool(extra)]
    return {
        "recall": len(signed & target) / len(target) if target else None,
        "precision": len(signed & target) / len(signed) if signed else None,
        "category": category,
        "matched": sorted(signed & target),
        "missing": sorted(missing),
        "extra": sorted(extra),
    }


def closest_union(groups, signed):
    """Choose one alternative per group, each a set, so that the union has the fewest missing plus extra members.

    Ties go to more matched members, then to the first union in sorted order, as in closest_set. An alternative
    that shares no member with the signed set or with another group adds exactly its own members as missing,
    whatever the other groups choose, so only the smallest such alternative of a group (first in sorted order
    among equals) is tried. The result equals the exhaustive search.
    """
    groups_with = Counter(member for group in groups for member in frozenset().union(*group))
    choices = []
    for group in groups:
        isolated = [
            option for option in group if not option & signed and all(groups_with[member] == 1 for member in option)
        ]
        smallest = min(isolated, key=lambda option: (len(option), sorted(option)), default=None)
        choices.append([option for option in group if option not in isolated or option == smallest])
    candidates = {frozenset().union(*selection) for selection in product(*choices)}
    return min(candidates, key=lambda target: (len(signed ^ target), -len(signed & target), sorted(target)))


@lru_cache(maxsize=4)
def catalogue_keys(names):
    return frozenset(map(name_key, names))


def expression_tokens(chunk, catalogue):
    # Match the longest catalogue literal first. Parentheses and the word "and"
    # can be part of a single product's name.
    parts = OPERATORS.split(chunk.lower())
    pos = 0
    while pos < len(parts):
        if not parts[pos].strip():
            pos += 1
            continue
        for end in range(len(parts), pos, -1):
            literal = "".join(parts[pos:end]).strip()
            if literal in catalogue:
                yield "drug", literal
                pos = end
                break
        else:
            token = parts[pos].strip()
            if token not in ("and", "or", "(", ")"):
                raise ValueError(f"Medication name outside the shared catalogue: {token!r}")
            yield token, token
            pos += 1


@dataclass(frozen=True)
class PrescriptionReference:
    # Each group contributes one drug. A singleton is a fixed requirement.
    groups: tuple

    @classmethod
    def fixed(cls, names):
        return cls(tuple((name,) for name in sorted({name_key(n) for n in names})))

    @classmethod
    def from_expression(cls, text, catalogue):
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Empty physician medication expression")
        groups = []
        for chunk in re.split(r"[、\r\n]+", text.strip()):
            if not chunk.strip():
                continue
            clauses = [[]]
            for kind, value in expression_tokens(chunk, catalogue):
                if kind == "and":
                    clauses.append([])
                else:
                    clauses[-1].append((kind, value))
            for clause in clauses:
                if clause[:1] == [("(", "(")] and clause[-1:] == [(")", ")")]:
                    clause = clause[1:-1]
                if (
                    len(clause) % 2 != 1
                    or any(k != "drug" for k, _ in clause[::2])
                    or any(k != "or" for k, _ in clause[1::2])
                ):
                    raise ValueError("Use a and (b or c), with one drug on each side of or")
                groups.append(tuple(sorted({name for _, name in clause[::2]})))
        if not groups:
            raise ValueError("Empty physician medication expression")
        return cls(tuple(dict.fromkeys(groups)))

    @property
    def names(self):
        return {name for group in self.groups for name in group}

    def closest_set(self, signed):
        """Choose a permitted set with the fewest missing plus extra names."""
        frequency = Counter(name for group in self.groups for name in group)
        choices = []
        for group in self.groups:
            hits = tuple(n for n in group if n in signed)
            options = hits or group
            # Disjoint groups can resolve their ties independently.
            choices.append(options if any(frequency[n] > 1 for n in options) else options[:1])
        candidates = (frozenset(selection) for selection in product(*choices))
        return min(candidates, key=lambda target: (len(signed ^ target), -len(signed & target), tuple(sorted(target))))

    def compare(self, observed, *, allow_empty=False):
        if (not allow_empty and not observed) or len(set(observed)) != len(observed):
            raise ValueError("Distinct, nonempty signed catalogue names are required")
        signed = {name_key(n) for n in observed}
        target = self.closest_set(signed)
        return {
            **agreement(signed, target),
            "reference_groups": [list(group) for group in self.groups],
            "compared_reference_names": sorted(target),
        }

    def compare_identities(self, observed, identity, *, allow_empty=False):
        """Compare after replacing each name with its identity set, such as the drug's active ingredients.

        Names with one identity are interchangeable: another product of the same drug matches, and signed names
        that share an identity count once. The permitted reference sets are the identities of the permitted name
        sets: each takes one alternative per group, as in compare, and unites their identities.
        """
        if (not allow_empty and not observed) or len(set(observed)) != len(observed):
            raise ValueError("Distinct, nonempty signed catalogue names are required")
        # Equal alternatives within a group are one choice. Groups stay separate even when equal, because two
        # groups may pick different alternatives.
        groups = tuple(tuple(sorted({identity(name) for name in group}, key=sorted)) for group in self.groups)
        signed = frozenset().union(*(identity(name) for name in observed))
        target = closest_union(groups, signed)
        return {
            **agreement(signed, target),
            "reference_groups": [[sorted(option) for option in group] for group in groups],
            "compared_reference": sorted(target),
        }
