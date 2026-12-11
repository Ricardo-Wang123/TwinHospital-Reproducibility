"""Ingredient identity for name-only ED scoring (catalogue-ingredients-v2).

Declared ingredients and recognized whole-product names take precedence. For other catalogue names, remove
presentation details, then resolve the ingredients of a combination. Keep mineral salts and identifying digits.
"""

from functools import lru_cache
import re

from twinhospital.handoff.medication_reference import native_ingredients, product_ingredients

RULE = "catalogue-ingredients-v2"

# Words that name a form, route, device, package or release type, or mark a catalogue entry, rather than a drug.
# They are dropped wherever they stand.
FORM_WORDS = frozenset(
    """
    tab tabs tablet tablets cap caps capsule capsules chewable chew disintegrating odt softgel gummy gummies sprinkles
    film wafer lozenge troche troches paste soln solution sol liq liquid susp suspension syrup elixir concentrate
    emulsion powder packet packets cream ointment oint lotion gel jelly foam shampoo rinse spray mist drops drop patch
    inj injection infusion drip bolus flush premix pca iv im sc subq intravenous intramuscular subcutaneous intradermal
    intrathecal epidural irrigation bladder oral po sl sublingual buccal pr rectal enema suppository supp vaginal insert
    nasal ophthalmic ophth opth eye otic ear topical transdermal viscous inhaler inh inhal inhalation inhaled neb
    nebulizer nebulized hfa mdi diskus ellipta respimat handihaler twisthaler respiclick pen kwikpen flexpen flextouch
    solostar autoinjector injector pump kit vial amp bag bottle cup syringe pak pack bulk ud er sr xl xr dr ec cr la ir
    ds pf extended delayed sustained immediate release enteric coated replacement brand nf otc
""".split()
)
# Salt and hydrate words. A part of two or more words drops them from its end, so the salts of one moiety meet.
SALT_WORDS = frozenset(
    """
    hydrochloride hcl hydrobromide hbr sulfate tartrate succinate citrate bromide chloride acetate phosphate carbonate
    gluconate mesylate maleate besylate fumarate pamoate hyclate tromethamine monohydrate sodium potassium calcium
    magnesium
""".split()
)
# A part whose first word, up to any hyphen, is one of these names a mineral salt, so potassium chloride and
# potassium phosphate stay apart.
MINERAL_WORDS = frozenset(
    """
    sodium potassium magnesium calcium iron ferrous ferric zinc lithium aluminum aluminium ammonium copper barium
    manganese chromium selenium cobalt strontium
    na k mg ca fe zn
""".split()
)
# A strength carries a unit. Digits in ingredient names such as B-12, D3 and Q10 stay.
NUMBER = r"(?:\d+(?:\.\d+)?|\.\d+)"
UNIT = r"(?:mcg|mg|gm|g|kg|ml|l|meq|mmol|units?|iu|%)"
STRENGTH = re.compile(
    rf"(?<!\w){NUMBER}(?:\s*[-/]\s*{NUMBER})*[-\s]*{UNIT}(?!\w)"
    rf"(?:\s*/\s*(?:{NUMBER}\s*)?{UNIT}(?!\w))?"
)
ANNOTATION = re.compile(r"\([^()[\]]*\)|\[[^()[\]]*\]")
QUALIFIER = re.compile(
    r"\b(?:(?:sugar|latex|alcohol|dye|gluten|preservative)[- ]free"
    r"|(?:extra|maximum|regular|double)[- ]strength|(?:high|low)[- ]dose)\b"
)
HYDRATES = {"monohydrate", "dihydrate", "trihydrate", "anhydrous"}
HYPHEN_PREFIXES = (
    "alpha",
    "anti",
    "beta",
    "delta",
    "depo",
    "gamma",
    "high",
    "iso",
    "low",
    "mono",
    "multi",
    "neo",
    "poly",
    "slow",
    "tri",
    "ultra",
)
HYPHEN_COMBINATION = r"(?<=[a-z]{3})" + "".join(rf"(?<!\b{p})" for p in HYPHEN_PREFIXES) + r"-(?=[a-z]{3})"
COMBINATION = re.compile(r"\s*(?:\bw/|(?<!\d)/(?!\d)|[+&]|\band\b|\bwith\b|" + HYPHEN_COMBINATION + r")\s*")
SALT_HYPHEN = re.compile(r"-(?=(?:" + "|".join(sorted(SALT_WORDS | HYDRATES)) + r")\b)")


def _parts(name):
    """Resolve a single earlier identity, including the components of a combination."""
    text = re.sub(r"\*[^*]*\*", " ", name)
    while ANNOTATION.search(text):
        text = ANNOTATION.sub(" ", text)
    text = re.split(r"[\[(]|\s+(?:in|for)\s+", text, maxsplit=1)[0]
    text = QUALIFIER.sub(" ", STRENGTH.sub(" ", text))
    text = re.sub(r"\b(extended|sustained|delayed|immediate|enteric)-(release|coated)\b", r"\1 \2", text)
    text = " ".join(re.sub(r"[,;:*]", " ", text).split()).strip()
    if not text:
        return frozenset()

    # A recognized whole product can encode more than one ingredient, for example a brand-name combination.
    whole = native_ingredients(text)
    if whole != {text}:
        return frozenset().union(*(_parts(part) or {part} for part in whole))
    found = set()
    for part in COMBINATION.split(SALT_HYPHEN.sub(" ", text)):
        tokens = (word.strip(".-") for word in part.split())
        words = [word for word in tokens if word and word not in FORM_WORDS]
        if not words:
            continue
        # Curated brand names may retain a device/form word, e.g. Ventolin HFA.
        aliases = native_ingredients(part)
        if aliases != {part}:
            found.update(frozenset().union(*(_parts(alias) or {alias} for alias in aliases)))
            continue
        mineral = words[0].split("-", 1)[0] in MINERAL_WORDS
        while len(words) > 1 and (words[-1] in HYDRATES or (not mineral and words[-1] in SALT_WORDS)):
            words.pop()
        ingredient = " ".join(words)
        if re.search(r"[a-z]", ingredient):
            found.update(native_ingredients(ingredient))
    return frozenset(found)


@lru_cache(maxsize=32768)
def name_ingredients(name):
    """Keep the earlier identity when all of its words are presentation details."""
    return frozenset().union(*(_parts(earlier) or {earlier} for earlier in native_ingredients(name)))


def catalogue_ingredients(product):
    """Use the explicit ingredients when a product declares them."""
    return product_ingredients(product) if product.get("ingredient") else name_ingredients(product["name"])
