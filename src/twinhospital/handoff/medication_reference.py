"""Ingredient identities and the retrospective primary-condition regimen."""

from functools import lru_cache
import re


# Naming equivalences for the retrospective medication-name endpoint.
LABELS = {
    "ipratropium+albuterol": "albuterol-ipratropium",
    "fluticasone propionate+salmeterol": "fluticasone-salmeterol",
    "trimethoprim+sulfamethoxazole": "sulfamethoxazole-trimethoprim",
    "sulfameth/trimethoprim ds": "sulfamethoxazole-trimethoprim",
    "salbutamol": "albuterol",
    "albuterol sulfate": "albuterol",
    "humalog": "insulin lispro",
    "lantus": "insulin glargine",
    "insulin (regular) for hyperkalemia": "insulin human regular",
    "heparin sodium": "heparin",
    "heparin (hemodialysis)": "heparin",
    "ipratropium-albuterol": "albuterol-ipratropium",
    "ipratropium bromide": "ipratropium",
    "ciprofloxacin hcl": "ciprofloxacin",
    "metoprolol xl (toprol xl)": "metoprolol",
    "metoprolol succinate": "metoprolol",
    "metoprolol tartrate": "metoprolol",
    "hydromorphone (dilaudid)": "hydromorphone",
    "metronidazole (flagyl)": "metronidazole",
    "tramadol (ultram)": "tramadol",
    "nitrofurantoin monohyd (macrobid)": "nitrofurantoin",
}


@lru_cache(maxsize=32768)
def drug_name(value):
    name = " ".join(value.strip().casefold().replace("_", " ").split())
    # Strip single dose/route markings only when attached to known named products.
    fixed = [
        (r"^(?:albuterol-ipratropium|ipratropium-albuterol)(?: neb)?$", "albuterol-ipratropium"),
        (r"^heparin flush(?: \([^()]*\))?$", "heparin"),
        (r"^lidocaine (?:viscous |jelly )?\d+(?:\.\d+)?%(?: patch| \(urojet\))?$", "lidocaine"),
        (r"^fluticasone-salmeterol(?: diskus)? \(\d+/\d+\)$", "fluticasone-salmeterol"),
        (r"^(hydrocodone-acetaminophen|buprenorphine-naloxone)(?: tablet)? \(\d+mg-\d+mg\)$", None),
    ]
    for pattern, repl in fixed:
        found = re.fullmatch(pattern, name)
        if found:
            return repl or found[1]
    name = re.sub(r"\s+\((?:sustained|extended|delayed|immediate) release\)$", "", name)
    name = re.sub(r"\s+(?:iv|po|neb soln|neb|inhaler|tablet|capsule|ec|er|odt|sl|xr|sr|xl)\s*$", "", name)
    name = re.sub(r"\s+\d+(?:\.\d+)?\s*(?:mg|mcg|g|ml|%)\s*(?:tablet|capsule|vial|neb soln)?\s*$", "", name)
    return LABELS.get(name, name).strip()


PRIMARY_SCOPE = "retrospective_ed_primary_condition_ingredient_reference"

# Used for native directory products that lack the structured ingredient field.
_NATIVE_INGREDIENTS = {
    "albuterol": ("proair hfa", "ventolin hfa", "albuterol inhaler (proair)"),
    "azithromycin": ("zithromax z-pak",),
    "doxycycline": ("doxycycline hyclate", "doxycycline monohydrate"),
    "furosemide": ("lasix", "furosemide (latex free)", "furosemide-heart failure"),
    "glimepiride": ("amaryl",),
    "glipizide": ("glucotrol", "glucotrol xl", "glipizide ir"),
    "insulin glargine": (
        "lantus solostar",
        "lantus u-100 insulin",
        "toujeo solostar",
        "insulin glargine (cvicu protocol)",
    ),
    "insulin lispro": ("humalog insulin", "humalog kwikpen", "humalog u-100 insulin"),
    "insulin human regular": (
        "insulin (regular)",
        "insulin (regular",
        "insulin regular",
        "insulin - regular",
        "insulin - insulin regular",
        "insulin human regular 100 units / 100 ml 0.9% sodium chloride",
        "humulin r",
        "humulin-r insulin (u-500)",
        "humulin r u-500 concentrated",
        "novolin r",
        "novolin r regular u-100 insuln",
        "insulin reg human (novolin r)",
        "*nf* insulin reg human (novolin r)",
        "insulin regular human (u-500)",
        "insulin regular human (u-500) (for insulin pump)",
    ),
    "ipratropium": ("ipratropium bromide mdi", "atrovent hfa"),
    "lisinopril": ("zestril", "prinivil"),
    "losartan": ("losartan potassium", "cozaar"),
    "metformin": ("metformin (glucophage)", "metformin xr (glucophage xr)", "glucophage", "glucophage xr"),
    "methylprednisolone": ("medrol", "solu-medrol", "methylprednisolone acetate", "methylprednisolone sodium succ"),
    "metoprolol": ("toprol xl", "lopressor", "metoprolol tartrate suspension"),
    "nitrofurantoin": (
        "macrobid",
        "macrodantin",
        "nitrofurantoin (macrodantin)",
        "nitrofurantoin macrocrystal",
        "nitrofurantoin macrocrystals",
        "nitrofurantoin monohyd/m-cryst",
    ),
    "prednisone": ("prednisone (self med)", "prednisone intensol"),
    "vancomycin": ("vancocin", "vancomycin oral liquid"),
}
_NATIVE_COMBINATIONS = {
    ("albuterol", "ipratropium"): (
        "albuterol-ipratropium",
        "ipratropium-albuterol inhalation spray",
        "combivent",
        "combivent respimat",
        "duoneb",
    ),
    ("fluticasone propionate", "salmeterol"): ("fluticasone-salmeterol", "advair diskus", "advair hfa"),
    ("sulfamethoxazole", "trimethoprim"): ("sulfamethoxazole-trimethoprim", "bactrim", "bactrim ds"),
    ("insulin lispro", "insulin lispro protamine"): (
        "insulin lispro 75/25",
        "insulin lispro protam-lispro",
        "humalog mix 75-25",
        "humalog mix 75-25 kwikpen",
    ),
    ("insulin human regular", "insulin human nph"): ("insulin human 70/30", "novolin 70/30", "humulin 70/30"),
    ("glyburide", "metformin"): ("glyburide/metformin",),
    ("glipizide", "metformin"): ("glipizide/metformin",),
    ("sitagliptin", "metformin"): ("sitagliptin-metformin", "janumet", "janumet xr"),
    ("hydrochlorothiazide", "losartan"): ("losartan-hydrochlorothiazide", "losartan/hctz", "hyzaar"),
    ("hydrochlorothiazide", "lisinopril"): ("lisinopril-hydrochlorothiazide", "lisinopril/hctz", "zestoretic"),
    ("ciprofloxacin", "dexamethasone"): ("ciprofloxacin-dexamethasone", "ciprodex"),
}
_NATIVE_NAMES = {name: (ingredient,) for ingredient, names in _NATIVE_INGREDIENTS.items() for name in names}
_NATIVE_NAMES.update({name: ingredients for ingredients, names in _NATIVE_COMBINATIONS.items() for name in names})


@lru_cache(maxsize=32768)
def native_ingredients(label):
    raw = " ".join(label.casefold().split())
    name = drug_name(raw)
    without_strength = re.sub(r"\s*\(\d[0-9./ %a-z-]*\)$", "", name)
    resolved = _NATIVE_NAMES.get(raw) or _NATIVE_NAMES.get(name) or _NATIVE_NAMES.get(without_strength)
    if not resolved:
        resolved = (name,)
    return frozenset(resolved)


def product_ingredients(product):
    declared = product.get("ingredient")
    if declared:
        return frozenset(drug_name(part) for part in declared.split("+"))
    return native_ingredients(product["name"])


def primary_regimen(reference):
    groups = {}
    for k in ("continued", "added"):
        values = reference[k]
        if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f"Invalid {k} ingredient list")
        groups[k] = {drug_name(v) for v in values}
    if not (groups["continued"] or groups["added"]) or groups["continued"] & groups["added"]:
        raise ValueError("The primary regimen must be nonempty and its two groups must be disjoint")
    return groups
