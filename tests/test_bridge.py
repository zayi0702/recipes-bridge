import importlib.util, pathlib, sys
spec = importlib.util.spec_from_file_location(
    "bridge", pathlib.Path(__file__).parent.parent / "bridge.py")
b = importlib.util.module_from_spec(spec); spec.loader.exec_module(b)

cards = [
    {"slug": "a", "title": "Ayam Goreng", "description": "", "tags": ["ayam", "chicken", "goreng", "fried"],
     "categories": ["Ayam", "Chicken"], "tools": ["teflon", "nonstick-pan"], "minutes": 30,
     "favourite": False, "last_cooked": "", "added_at": "2026-12-01", "has_image": True},
    {"slug": "b", "title": "Sup Telur", "description": "", "tags": ["telur", "egg"],
     "categories": ["Telur", "Eggs"], "tools": [], "minutes": None,
     "favourite": False, "last_cooked": "", "added_at": "2026-12-02", "has_image": False},
    {"slug": "c", "title": "Chicken Soup", "description": "", "tags": ["ayam", "chicken", "kuah", "soup"],
     "categories": ["Ayam", "Chicken"], "tools": [], "minutes": 45,
     "favourite": True, "last_cooked": "", "added_at": "2026-12-03", "has_image": True},
]
foods = {"a": ["ayam (chicken)", "minyak (oil)"], "b": ["telur (egg)"],
         "c": ["ayam (chicken)", "wortel (carrot)"]}

# Bilingual search agrees.
ayam = [c["slug"] for _, c in b.search_cards(cards, foods, "ayam")]
chicken = [c["slug"] for _, c in b.search_cards(cards, foods, "chicken")]
assert set(ayam) == set(chicken) == {"a", "c"}, (ayam, chicken)
# Typo tolerance.
assert b.search_cards(cards, foods, "ayamm"), "typo"
# Fridge ranking + missing named.
fridge = b.fridge_cards(cards, foods, ["ayam", "wortel"])
assert fridge[0][2]["slug"] == "c" and fridge[0][1] == []
assert fridge[1][2]["slug"] == "a" and fridge[1][1] == ["wortel"]
# Twin pairing: ayam/chicken one chip.
tags = b.pair_twins(cards, "tags")
pair = [t for t in tags if set(t["values"]) == {"ayam", "chicken"}]
assert pair and pair[0]["count"] == 2 and pair[0]["id_label"] == "ayam", tags
cats = b.pair_twins(cards, "categories")
assert any(set(t["values"]) == {"Ayam", "Chicken"} for t in cats), cats
# Minutes + servings parsing.
assert b.parse_minutes({"name": "10 Menit Jadi! Nasi"}) == 10
assert b.parse_minutes({"name": "X", "totalTimeSeconds": 1800}) == 30
assert b.parse_servings({"recipeYield": "5-6 porsi"}) == 5.5
assert b.parse_servings({"recipeYield": "2 porsi"}) == 2.0
assert b.parse_servings({"recipeYield": None}) is None
# Ingredient options split both languages.
opts = b.ingredient_options(cards * 2, {**foods, **{k + "2": v for k, v in foods.items()}})
print("bridge tests PASS")
