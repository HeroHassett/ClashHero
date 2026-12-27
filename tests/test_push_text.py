"""What leaders type into a push event's form. A line is read exactly as meant or refused: a misread
one pays the wrong person."""

import random
import re
import time

from clashhero.repos.push_rules import Part
from clashhero.repos.push_text import players_text, read_days, read_players, read_prizes

# ------------------------------------------------------------------ days


def test_days_are_a_whole_number_up_to_the_season_s_28():
    assert [read_days(t) for t in ("0", "14", " 7 ", "28")] == [0, 14, 7, 28]
    assert [read_days(t) for t in ("29", "-1", "", "ten", "14.5", "1 4", "100")] == [None] * 7
    # The way the rules of an event say it.
    assert [read_days(t) for t in ("14+", "14 days", "14+ days", "1 Day")] == [14, 14, 14, 1]
    assert read_days("29+ days") is None


# ------------------------------------------------------------------ players

MEMBERS = {
    "#2PP0": "Alice",
    "#8QQ2": "Bob",
    "#9LL8": "Lucy",
    "#2YY9": "Smith, John",
    "#8GG0": "2 Fast",
    "#9RR2": "Max",
    "#2JJ8": "max",
    "#8CC9": "Ｚｏｅ",
    "#9UU0": "-Neo-",
}


def tags(text):
    """The tags read from ``text``, with nothing to complain about."""
    read = read_players(text, MEMBERS)
    assert not read.problems, read.problems
    return [tag for tag, _ in read.players]


def problem(text):
    """The one problem with ``text``."""
    [sentence] = read_players(text, MEMBERS).problems
    return sentence


def test_a_line_with_tags_gives_those_tags_and_nothing_else():
    text = "1. Bob  #2PP0  5414 cups\n(#8QQ2), `#2LL2`\n\nLucy | #9LLO"
    read = read_players(text, MEMBERS)
    # Bob's name is beside Alice's tag: the tag counts. #2LL2 isn't in the clan. The letter O is a zero.
    assert read.players == (("#2PP0", "Alice"), ("#8QQ2", "Bob"), ("#2LL2", None), ("#9LL0", None))
    assert not read.problems and not read.repeated
    assert tags("Bob __#8QQ2__, **#9LL8**\n＃2ppo") == ["#8QQ2", "#9LL8", "#2PP0"]


def test_a_member_s_name_beside_other_players_tags_isn_t_left_out_quietly():
    for text in ("#2PP0, Bob", "Bob, #2PP0", "#2PP0, 2. bob, #9LL8"):
        name = text.replace("#2PP0, ", "").replace(", #2PP0", "").replace(", #9LL8", "")
        assert problem(text) == (
            f'Only the tags in "{text}" count, but "{name}" is another member. Write their tag as well.'
        ), text
    # Their own tag is there, or it's nobody's name in the clan.
    assert tags("Alice, #2PP0") == tags("#2PP0, Alice") == tags("#2PP0, 5414, co-leader") == ["#2PP0"]
    assert tags("Bob, #2PP0, #8QQ2") == ["#2PP0", "#8QQ2"]


def test_a_line_without_a_tag_is_a_member_s_name():
    assert tags("Alice\nBOB\n  lucy ") == ["#2PP0", "#8QQ2", "#9LL8"]
    assert tags("zoe\nＡlice") == ["#8CC9", "#2PP0"]


def test_what_can_t_be_seen_in_a_name_makes_no_difference():
    # Copied from a post, a name has lost its direction marks, or got some.
    clan = {"#2PP0": "\u202eAlice\u202c", "#8QQ2": "Bob❤", "#9LL8": "Max", "#2JJ8": "M\u200bax"}
    read = read_players("Alice\n\u200b\n\u2068Bob❤\ufe0f\u2069", clan)
    assert [tag for tag, _ in read.players] == ["#2PP0", "#8QQ2"] and not read.problems
    read = read_players("Max", clan)  # both look like this
    assert not read.players and "#9LL8" in read.problems[0] and "#2JJ8" in read.problems[0]


def test_list_numbers_and_bullets_are_dropped():
    assert tags("1. Alice\n2) Bob\n3 - Lucy\n4 Zoe") == ["#2PP0", "#8QQ2", "#9LL8", "#8CC9"]
    assert tags("1: Alice\n- 2.Bob") == ["#2PP0", "#8QQ2"]
    for bullet in "-–—•·*▪●◦‣>":
        assert tags(f"{bullet} Alice\n{bullet}Bob") == ["#2PP0", "#8QQ2"], bullet
    assert tags("- Alice\n• Bob\n* Lucy\n- 4. Zoe\n#5 -Neo-") == ["#2PP0", "#8QQ2", "#9LL8", "#8CC9", "#9UU0"]
    assert tags("2 Fast\n- 2 Fast\n7. 2 Fast") == ["#8GG0"]  # here the 2 is part of the name


def test_a_number_that_may_belong_to_the_name_is_a_problem():
    both = {"#2PP0": "Fast", "#8QQ2": "2 Fast"}
    read = read_players("2 Fast", both)
    assert not read.players
    assert '"2 Fast"' in read.problems[0] and "#2PP0" in read.problems[0] and "#8QQ2" in read.problems[0]


def test_names_can_be_separated_by_commas():
    assert tags("Alice, bob,Lucy,") == ["#2PP0", "#8QQ2", "#9LL8"]
    assert tags("Smith, John\nsmith,  john") == ["#2YY9"]  # the whole line is a name


def test_a_name_nobody_or_more_than_one_member_has_is_a_problem():
    unknown = 'Nobody in the clan is called {}. Names can change, so write the tag, like "#2PP0JCCL".'
    for text in ("Zed", "1. Alice 5414", "Alice - 5414", "@Alice", "Alice & Bob"):  # it never guesses
        assert problem(text) == unknown.format(f'"{text}"')
    assert problem("Max") == (
        '"Max" can be 2 players in the clan (#9RR2, #2JJ8). Write the tag of the one you mean.'
    )
    read = read_players("Alice, Zed, Yan, Bob", MEMBERS)  # the others on the line still count
    assert read.players == (("#2PP0", "Alice"), ("#8QQ2", "Bob"))
    assert read.problems == (unknown.format('"Zed" or "Yan"'),)


def test_a_bare_word_is_never_a_tag():
    for word in ("Guy", "Roy", "8QQ2", "Cool"):  # made of letters a tag can have
        read = read_players(word, MEMBERS)
        assert not read.players and f'"{word}"' in read.problems[0]


def test_a_tag_with_letters_a_tag_can_t_have_is_a_problem():
    read = read_players("Bob #8QQ2 #2PPX\n#ABC1", MEMBERS)
    assert read.players == (("#8QQ2", "Bob"),)
    assert len(read.problems) == 2 and '"#2PPX"' in read.problems[0] and '"#ABC1"' in read.problems[1]
    assert "0289PYLQGRJCUV" in read.problems[0]


def test_someone_listed_twice_counts_once():
    read = read_players("Bob\nAlice #2PP0\n#8QQ2\nbob\nLucy", MEMBERS)
    assert read.players == (("#8QQ2", "Bob"), ("#2PP0", "Alice"), ("#9LL8", "Lucy"))
    assert read.repeated == ("#8QQ2",) and not read.problems
    assert read_players("Alice, Lucy, Alice", MEMBERS).repeated == ("#2PP0",)
    assert read_players("#8QQ2 #8QQ2", MEMBERS).repeated == ("#8QQ2",)


def test_the_form_starts_with_lines_that_read_back_as_the_members():
    assert players_text({"#2PP0": "Alice", "#8QQ2": "Bob"}) == "#2PP0 Alice\n#8QQ2 Bob"
    assert players_text({}) == "" and not read_players("", MEMBERS).players
    odd = MEMBERS | {"#2VV2": "#8QQ2", "#8VV8": "No. #1fan", "#9VV9": "a\nb", "#0VV0": "＃9LL8"}
    odd |= {"#2UU2": "Zoe, Bob", "#8UU8": "Alice,"}  # with another member's name
    read = read_players(players_text(odd), odd)
    assert read.players == tuple(odd.items()) and not read.problems and not read.repeated


def test_problems_stay_short():
    assert "…" in problem("Zed" * 100) and len(problem("Zed" * 100)) < 200
    many = problem(", ".join(f"Zed {n}" for n in range(500)))
    assert '"Zed 4" or 495 more' in many and len(many) < 200
    assert len(problem(" ".join(f"#ABC{n}" for n in range(500)))) < 250


# ------------------------------------------------------------------ prizes


def money(amount, unit="$"):
    return Part(unit, round(amount * 100))


def prizes(text, *, ranks=False):
    """What ``text`` is read as, with nothing to complain about: (first, last, *parts) of each prize."""
    read = read_prizes(text, ranks=ranks)
    assert not read.problems, read.problems
    return [(b.first, b.last, *b.prize) for b in read.brackets]


def refused(text, *, ranks=False):
    """The one problem with ``text``, which gives no prize at all."""
    read = read_prizes(text, ranks=ranks)
    assert not read.brackets, (text, read.brackets)
    [sentence] = read.problems
    return sentence


def test_a_place_and_then_its_prize():
    for text in (
        "1st $50",
        "1st: $50",
        "1st - $50",
        "1st = 50 $",
        "1 $50",
        "1. 50$",
        "1) $ 50",
        "1: 50$",
        "1 - 50 $",
    ):
        assert prizes(text) == [(1, 1, money(50))], text
    for text in (
        "#1 $50",
        "1st place: $50",
        "1ST PRIZE - $50",
        "1st$50",
        "1st.$50",
        "1st :- 50$",
        "Place 1: $50",
    ):
        assert prizes(text) == [(1, 1, money(50))], text
    for text in ("1.: $50", "1. - 50$", "1.) 50 $", "1) - $50", "1)$50", "1st, $50", "1st, 50 $", "1, $50"):
        assert prizes(text) == [(1, 1, money(50))], text
    for text in ("1,$50", "1st.50$", "1st rank: $50", "1st-place: $50"):
        assert prizes(text) == [(1, 1, money(50))], text
    for text in ("5th-10th $10", "5-10 $10", "5-10th: 10$", "5th - 10: $10", "5 to 10 $10", "#5-#10 $10"):
        assert prizes(text) == [(5, 10, money(10))], text
    for text in ("5–10 $10", "5th — 10th — $10", "5−10 - 10 $", "5--10 -- $10", "Places 5-10: $10"):
        assert prizes(text) == [(5, 10, money(10))], text
    assert prizes("5.-10. 10$\n11. - 20.: 5$") == [(5, 10, money(10)), (11, 20, money(5))]
    for text in ("Top 10 $10", "top10: $10", "TOP 10 - 10 $", "Top #10 $10", "1-10 $10"):
        assert prizes(text) == [(1, 10, money(10))], text
    assert prizes("Top 1-3 $20\nTop 4-10: $10") == [(1, 3, money(20)), (4, 10, money(10))]
    for text in ("Top 1,000 $10", "Top 1000: $10", "Top 1 000 $10", "1-1.000 $10", "Rank 1-1,000 $10"):
        assert prizes(text, ranks=True) == [(1, 1000, money(10))], text


def test_the_currency_can_be_on_either_side():
    for text in ("1st $50", "1st 50$", "1st $ 50", "1st 50 $"):
        assert prizes(text) == [(1, 1, money(50))], text
    # EUR and GBP are the euro and the pound; "$" may not be US dollars, so it stays apart from USD.
    units = {"€50": "€", "50 EUR": "€", "eur50": "€", "50£": "£", "GBP 50": "£"}
    units |= {"USD 50": "USD", "50 usd": "USD", "US$50": "US$", "50 us$": "US$"}
    for text, unit in units.items():
        assert prizes(f"1st {text}") == [(1, 1, money(50, unit))], text
    assert prizes("1st€50\n2nd£40") == [(1, 1, money(50, "€")), (2, 2, money(40, "£"))]


def test_a_mark_before_three_digits_groups_thousands():
    for text, amount in {
        "$1,000": 1000,
        "1.000 $": 1000,
        "$1000": 1000,
        "$1,250,000": 1_250_000,
        "2.500.000 $": 2_500_000,
        "$10.50": 10.5,
        "10,50 $": 10.5,
        "$10.5": 10.5,
        "1 000 $": 1000,
        "1 000,50 $": 1000.5,
        "1 000.50 $": 1000.5,
        "$1,000.50": 1000.5,
        "1.000,50 $": 1000.5,
        "$0.75": 0.75,
    }.items():
        assert prizes(f"1st {text}") == [(1, 1, money(amount))], text


def test_each_is_what_a_range_means_anyway():
    for text in (
        "5th-10th $10 each",
        "5-10 $10 per player",
        "5-10 $10 per person",
        "Top 10: 10$ EACH",
        "$10 5th-10th each",
        "$10 Top 10 each",
    ):
        [(_, last, prize)] = prizes(text)
        assert (last, prize) == (10, money(10)), text


def test_a_prize_and_then_its_place():
    for text in (
        "$50 1st",
        "50$ 1st",
        "50 $ 1st place",
        "$50 for 1st",
        "50$ for the 1st place",
        "$50: #1",
        "$50 - 1st",
    ):
        assert prizes(text) == [(1, 1, money(50))], text
    for text in ("$10 5th-10th", "$10 5-10th", "10$ for 5th to 10th", "$10 each: #5-10", "$10 - 5th - 10"):
        assert prizes(text) == [(5, 10, money(10))], text
    for text in ("$10 Top 10", "10 $ for the top 10", "$10 each for Top 10"):
        assert prizes(text) == [(1, 10, money(10))], text
    assert prizes("$1,000 1st") == [(1, 1, money(1000))]
    assert prizes("$10 Top 1,000", ranks=True) == [(1, 1000, money(10))]


def test_after_a_prize_a_bare_number_is_not_a_place():
    for text in ("$50 1", "$10 5-10", "50$ for 1", "$10 5 to 10"):
        assert f'"{text}"' in refused(text)
    # 50 dollars for the 1st, or 1 dollar for the 50th?
    for text in ("50$ 1", "50 $ 1", "50$1", "50 USD 1", "5 $ 10", "50 € 1"):
        assert f'"{text}"' in refused(text)
    assert prizes("5 $10") == [(5, 5, money(10))]  # the sign is at the 10


def test_each_after_a_bare_number_may_mean_that_many_players():
    for text in ("10 $5 each", "10 - $5 each", "10: 5$ per player"):
        assert refused(text) == TWO_WAYS.format(f'"{text}"')
    assert prizes("10th $5 each") == [(10, 10, money(5))]


def test_several_prizes_on_a_line():
    clan = [(1, 1, money(50)), (2, 2, money(40)), (5, 10, money(10))]
    for text in (
        "1st $50, 2nd $40, 5th-10th $10",
        "1st $50,2nd $40,5th-10th $10",
        "1 $50; #2 $40; 5th–10th: $10",
        "1st $50 , 2nd $40 ;5th to 10th $10",
        "$50 1st, $40 2nd, $10 5th-10th",
        "50$ 1st,40$ 2nd,10$ 5th-10th",
        "$50 for 1st; $40 for 2nd; $10 for 5-10th",
        "1st $50\n\n$40 2nd\r\n5-10 $10",  # each line in its own order
    ):
        assert prizes(text) == clan, text
    assert prizes("1st $50,2nd $40,3rd $30")[2:] == [(3, 3, money(30))]
    ranked = [(1, 100, money(25)), (1, 1000, money(10)), (1001, 2000, money(5))]
    for text in (
        "Top 100 $25, Top 1,000 $10, 1,001st-2,000th $5",
        "$25 Top 100, $10 Top 1,000, $5 1,001st-2,000th",
        "Rank 1-100: 25$; rank 1-1000: 10$; rank 1001-2000: 5$",
    ):
        assert prizes(text, ranks=True) == ranked, text


def test_a_comma_inside_a_number_does_not_split_it():
    assert prizes("1st $1,000, 2nd $1,500") == [(1, 1, money(1000)), (2, 2, money(1500))]
    assert prizes("1,000$ 1st, 1,500$ 2nd") == [(1, 1, money(1000)), (2, 2, money(1500))]
    assert prizes("1st 10,50€, 2nd 5,50€") == [
        (1, 1, money(10.5, "€")),
        (2, 2, money(5.5, "€")),
    ]
    assert prizes("10,50€ 1st,5,50€ 2nd") == [
        (1, 1, money(10.5, "€")),
        (2, 2, money(5.5, "€")),
    ]
    # Cut at its comma, this would give $10 to the top 3 and $5 to the 5th to 10th.
    for text in ("Top 3 $10,5-10th $5", "Top 3 $10,05 - 10th $5", "Top 3 $10,5 to 10th $5"):
        refused(text)
    refused("Top 100 $10,1,101st-2,000th $5", ranks=True)  # the 101st to 2,000th?
    # Before "2nd" it can only be the end of a prize.
    assert prizes("1st,$1,000,2nd,$500") == [(1, 1, money(1000)), (2, 2, money(500))]
    assert prizes("$50,1st\n$10,5th-10th") == [(1, 1, money(50)), (5, 10, money(10))]


def test_a_line_counts_whole_or_not_at_all():
    # Cut at the commas this would give $50 to the 2nd and $40 to the 3rd.
    for text in (
        "1st, $50 2nd, $40 3rd, $30",
        "$50, 1st $40, 2nd $30, 3rd",
        "1st $50, 2nd 40",
        "$50 1st, 2nd",
    ):
        refused(text)
    read = read_prizes("1st $50, 2nd 40\n3rd $30\n4th, 5th", ranks=False)
    assert [(b.first, *b.prize) for b in read.brackets] == [(3, money(30))]
    assert len(read.problems) == 2 and '"2nd 40"' in read.problems[0]


def thing(text):
    return Part(text=text)


def test_other_prizes_come_after_a_colon():
    assert prizes("1st: Gold Pass") == [(1, 1, thing("Gold Pass"))]
    for text in ("1-3: Gold Pass each", "1-3: Gold Pass for each", "1-3: Gold Pass to each"):
        assert prizes(text) == [(1, 3, thing("Gold Pass"))], text
    assert prizes("1: 3 Gold Passes, 2nd: 1,000 gems") == [
        (1, 1, thing("3 Gold Passes")),
        (2, 2, thing("1,000 gems")),
    ]
    assert prizes("Top 10: Clan leader's skin (1 month)") == [(1, 10, thing("Clan leader's skin (1 month)"))]
    # Other currencies aren't added up, so they're kept as typed.
    assert prizes("1st: 50 CHF\n2nd: ₹500\n3rd: 20R$") == [
        (1, 1, thing("50 CHF")),
        (2, 2, thing("₹500")),
        (3, 3, thing("20R$")),
    ]
    # A space in a number only matters where it could be the end of the place.
    assert prizes("1st: 10 000 gems\n2: Phone S24 256 GB") == [
        (1, 1, thing("10 000 gems")),
        (2, 2, thing("Phone S24 256 GB")),
    ]
    # Three passes for the 1st, or one for each of three?
    for text in (
        "1-3 Gold Pass",
        "1 - 3 Gold Passes",
        "1st Gold Pass",
        "6th-10th 500 gems",
        "1st - Gold Pass",
    ):
        assert f'"{text}"' in refused(text)


def test_a_plus_joins_the_parts_of_a_prize():
    assert prizes("1st: $50 + Gold Pass") == [(1, 1, money(50), thing("Gold Pass"))]
    assert prizes("1st: Gold Pass+$20 each") == [(1, 1, thing("Gold Pass"), money(20))]
    assert prizes("1st $50 + 20€") == [(1, 1, money(50), money(20, "€"))]
    assert prizes("$50 + Nitro (1 month): 1st, $40 + 500 gems: 2nd") == [
        (1, 1, money(50), thing("Nitro (1 month)")),
        (2, 2, money(40), thing("500 gems")),
    ]
    for text in (
        "1st $50 + Gold Pass",
        "$50 + Gold Pass 1st",
        "1st: $50 +",
        "1st: + $50",
        "1st: Gold Pass + 20",
    ):
        assert f'"{text}"' in refused(text)


def test_a_prize_first_line_starts_with_money():
    # A heading or a rule would otherwise be read as a prize.
    for text in ("Gold Pass: 1st", "Winners: Top 10", "Gold Pass 1st"):
        assert f'"{text}"' in refused(text)


def test_text_that_hides_an_amount_or_another_place_is_not_a_prize():
    for text in (
        "1st: Gold Pass and $20",
        "1st: 50 euros",
        "1st: 50usd by PayPal",
        "1st: $25 gift card",
        "1st: Gold Pass 2nd: Silver Pass",
        "1st: $50 + 2ndEUR40",
        "1: Gold Pass 2: Silver Pass",
        "1: Gold Pass, 2 - Silver Pass",
        "1: Gold Pass 2 - Silver Pass",
        "4th: same as 3rd",
        "1st: Gold Pass, 500 gems",
        "Top 3: 1) Gold Pass",
        "$50 0005th-10th",  # $50 000, without the space after it
        "1st: 50",
        "1st: 1.000",
        "1st: Gold Pass,500 gems",
        "1st: Gold Pass; 500 gems",
        "1: Gold Pass 2 = 500 gems",
        "9: Gold Pass 10. 500 gems",
        "1st: TH18, Gold Pass",
        "1st: 25 EUR voucher",
        "1st: 25 GBP voucher",
        "1st: 1 euro",
        "1st: 1 dollar",
        "1st: 1 pound",
        "1st: 50 bucks",
        "1st: 50 quid",
        "1st: 50k",
        "1st: 1.5k",
        "1st: 1,5 k",
        "1st: 1k$",
        "1st: 1.5 k$",
        "1st: 1kUSD + $10",
        "6th-10th: 6x$10",
        "6th-10th: 6 x$10",
        "1st: !?",
    ):
        refused(text)


def test_decoration_is_ignored():
    for text in (
        "**1st** – $50",
        "**1st**50$",
        "- 1st $50",
        "• 1st: 50$ 💰",
        "> 🏆 __1st place__ — *$50*!",
        "## 1st $50.",
        "`1st`\t\u00a0$50,",
        "1st 🏆\ufe0f $50 🎉🎉",
        "1🏆50 $",
        "1st ➡\ufe0f $50",
        "1st → $50",
        "1st→50 $",
        "1→$50",
        "1st -> $50",
        "➡\ufe0f 1st $50 ⬅\ufe0f",
        "→ 1st: ➡\ufe0f 50 $ →",
        "1st ➡\ufe0f➡\ufe0f 50 $",
        "**1st** → **50** $",
        "1st ~ $50",
        "~~1st~~ $50",
        "~ 1st $50",
        "\u200e1\u200bst $50\u2069",
        "<:cup:123456789012345678> 1st: $50 <a:yay:123456789012345678>",
        "👍\U0001f3fd 1st $50",
        "1\ufe0f\u20e3 $50",
        "– $50 1st 🏆",
        "◾ 1st $50‼\ufe0f",
        "ℹ\ufe0f 1st $50⁉\ufe0f",
    ):
        assert prizes(text) == [(1, 1, money(50))], text
    for bullet in "-•·‣»":
        assert prizes(f"{bullet} 1st $50\n{bullet}2nd $40") == [(1, 1, money(50)), (2, 2, money(40))], bullet
    assert prizes("🏆 1st: 🎟\ufe0f **Gold Pass** 🎉") == [(1, 1, thing("Gold Pass"))]
    assert prizes("\n---\n🏆🏆\n1st $50\n```\n") == [(1, 1, money(50))]


def test_what_stands_between_two_digits_is_no_decoration():
    # Without the "~" that would be $3,500 for the 1st instead of $500 for the 1st to 3rd.
    for text in (
        "1~3,500 $",
        "1~~3,500 $",
        "1~3 $20",
        "1`50 $",
        "1*50 $",
        "1_50 $",
        "1→50 $",
        "1 ~ 3,500 $",
        "1st\u2003~\t3,500 $",
        "2nd ~ 3,500 $",
        "**1st** ~ 3,500 $",
        "_1st_ ~ **3**,500 $",
        "14th～19,10 $",
        "🥇 ~ 3,500 $",
        "1st $5’0",
        "1st $50¹",
    ):
        refused(text)
    assert prizes("**1** **$50**\n2 -> $40\n3 → $30") == [
        (1, 1, money(50)),
        (2, 2, money(40)),
        (3, 3, money(30)),
    ]


def test_two_numbers_are_never_joined():
    # "1 500 $" is $500 for the 1st place to some and $1,500 to others. Only before a 0 is a space sure to be
    # in a number, also where something else stood between the two.
    for text in (
        "1st 1 500 $",  # a list number, or a medal beside the place's number
        "1. 1 500 $",
        "1 500 $ 1st",
        "1st 5 100 $",  # a range without its dash
        "5 10 100 $",
        "1st, 5 100 $",
        "1st: 1 500 $",
        "Top 3: $300 200 100",
        "Top 1 100 $25",
        "$25 Top 100 200",
        "1st-place 2 700 $",  # not the 1st to 2nd place
    ):
        assert refused(text, ranks=True) == TWO_WAYS.format(f'"{text}"'), text
    for text in (
        "🥇 1 500 $",
        "1\ufe0f\u20e3 500 $ 🥇",
        "1st ~ 5 100 $",
        "1st~5 100 $",
        "1st ➡\ufe0f 5 100 $",
        "1st > 5 100 $",
        "5th ⭐ 10 100 €",
        "6th-10th: 6 * 100 $",
        "1st: 500 🏆 500 $",
        "Top 1 ~ 100 $25",
        "Top 101 ⭐ 250: $20",
        "$25 Top 101 ~ 250",
        "🥇 1.50 $",  # "1." and $50?
        "2,5 € 🥈",
        "🥇1.500€",
        "2.300 € 🥈",
    ):
        refused(text, ranks=True)
    assert prizes("Top 3 1.500 €\nTop 10 1.50 €") == [(1, 3, money(1500, "€")), (1, 10, money(1.5, "€"))]
    assert prizes("🥇: 1.500 $\n🥈 $2.50\n🥉 3.000 $\n4th 4,500 $\n5th 2.50 $") == [
        (1, 1, money(1500)),
        (2, 2, money(2.5)),
        (3, 3, money(3000)),
        (4, 4, money(4500)),
        (5, 5, money(2.5)),
    ]


def test_a_list_of_amounts_is_not_one_amount():
    # One for each place, from the highest down. In "5-10 62,50 €" there would be too few.
    for text in (
        "Top 3: $300,200,100",
        "Top 2: $50,40",
        "Top 2: $50,50",
        "1st-2nd 10,5 €",
        "$50,40 Top 2",
        "Top 100,200: $25",
        "Top 100.200: $25",
    ):
        assert refused(text, ranks=True) == TWO_WAYS.format(f'"{text}"'), text
    assert prizes("1st $50,40\n2-3 1,500 $\n4-5 7,50 €\n6-7 1.500,25 €\n8-10 62,50 €") == [
        (1, 1, money(50.4)),
        (2, 3, money(1500)),
        (4, 5, money(7.5, "€")),
        (6, 7, money(1500.25, "€")),
        (8, 10, money(62.5, "€")),
    ]


def test_an_arrow_stands_between_a_place_and_its_prize():
    assert prizes("1 → 500 $\n2-3 ➡\ufe0f 100 $\n4th ➡\ufe0f 5,50 €\n5→ 5 $") == [
        (1, 1, money(500)),
        (2, 3, money(100)),
        (4, 4, money(5.5, "€")),
        (5, 5, money(5)),
    ]


def test_an_arrow_before_the_place_may_be_a_range():
    for text in ("$10,5 → 10th", "$10,5 ➡\ufe0f #10", "**$10,5** → 10th", "$10,5 ~ #10"):
        refused(text)  # $10 for the 5th to 10th?
    assert prizes("$7.50 → 1st, $2.50 → 5th\n1 $ → 6th-10th") == [
        (1, 1, money(7.5)),
        (5, 5, money(2.5)),
        (6, 10, money(1)),
    ]


def test_a_more_than_sign_is_no_quote():
    # A quote starts with "> ". ">10: $5" is for everyone after the 10th.
    for text in (">10: $5", ">10 $5", ">5th: $5", "1st >$50"):
        assert f'"{text}"' in refused(text)
    for text in ("> 1st $50", ">>> 1st $50", "1st > $50", "1st => $50", "1st =>$50"):
        assert prizes(text) == [(1, 1, money(50))], text


def test_a_number_of_prizes_is_not_a_place():
    for text in ("3 * 50 $", "3 💰 * 💰 50 $", "3 ✖\ufe0f $50", "3 for $50", "3x $50"):
        refused(text)
    for sign in "$€£":
        refused(f"3*{sign}50")
        refused(f"3 * {sign}50")
    assert prizes("*3rd* $50\n**4** **$50**\n**5**$50") == [(n, n, money(50)) for n in (3, 4, 5)]


def test_letters_and_digits_of_other_fonts_are_letters_and_digits():
    for text in ("１ｓｔ：＄５０", "1st： 50＄", "𝟭𝘀𝘁 $𝟱𝟬", "🥇 １st: ５０ $"):
        assert prizes(text) == [(1, 1, money(50))], text
    assert prizes("1st: ５０ ＥＵＲ\n2nd: 𝟓𝟎 𝐔𝐒𝐃") == [(1, 1, money(50, "€")), (2, 2, money(50, "USD"))]
    for text in ("1st $50²", "1st $5½"):
        refused(text)


def test_emoji_that_say_something_are_no_decoration():
    for text in (
        "5\ufe0f\u20e3-🔟 $10",  # keycap 5, keycap 10
        "5➖10 $10",  # heavy minus
        "5〜10 $10",  # wave dash
        "5th-10th: $10",
    ):
        assert prizes(text) == [(5, 10, money(10))], text
    # The "TOP" arrow only decorates a "top" that has its number.
    for text in ("🔝 10 $10", "🔝 Top 10 $10", "🔝 top10: $10", "__Top__ 🔝 #10: $10"):
        assert prizes(text) == [(1, 10, money(10))], text
    assert prizes("🔝 10: $10 + top role") == [(1, 10, money(10), thing("top role"))]
    assert prizes("🔝 1st $50") == [(1, 1, money(50))]
    assert prizes("1st: $50 ➕ Gold Pass") == [(1, 1, money(50), thing("Gold Pass"))]
    refused("5-♾\ufe0f $5")  # from the 5th on


def test_a_keycap_ends_where_its_emoji_ends():
    for text in ("1\ufe0f\u20e3-3\ufe0f\u20e350 $", "1\ufe0f\u20e3-3\u20e3\u200b$50"):
        assert prizes(text) == [(1, 3, money(50))], text
    assert prizes("6-🔟5 $\n1\ufe0f\u20e31\ufe0f\u20e3$5") == [(6, 10, money(5)), (11, 11, money(5))]
    refused("4\ufe0f\u20e3-5\ufe0f\u20e3100 $")  # 4th and 5th: $100, or 4th: $5,100?
    for text in ("10 $1\ufe0f\u20e3", "10 €1\ufe0f\u20e3", "10 £1\ufe0f\u20e3", "10 EUR1\ufe0f\u20e3"):
        refused(text)  # not 1 for the 10th
    assert prizes("Top1\ufe0f\u20e30\ufe0f\u20e3: 5\ufe0f\u20e30\ufe0f\u20e3$") == [(1, 10, money(50))]


def test_medals_are_the_first_three_places():
    clan = [(1, 1, money(50)), (2, 2, money(40)), (3, 3, money(30))]
    for text in (
        "🥇 $50\n🥈 $40\n🥉 $30",
        "🥇$50, 🥈$40, 🥉$30",
        "$50 🥇, $40 🥈, $30 🥉",
        # Beside its own place a medal only decorates.
        "🥇 1st: $50\n🥈 2nd: $40\n3rd place: $30 🥉",
        "🥇 #1: $50\n🥈 #2: $40\n#3 - $30 🥉",
        "🥇 _1st_ $50, 🥈 **2nd** $40, 🥉 `3rd` $30",
    ):
        assert prizes(text) == clan, text
    assert prizes("1st $1,000 🥇, 2nd 1,000.50 € 🥈") == [(1, 1, money(1000)), (2, 2, money(1000.5, "€"))]
    assert prizes("🥇: Gold Pass") == [(1, 1, thing("Gold Pass"))]
    assert prizes("🥇-🥉 $20") == [(1, 3, money(20))]
    assert prizes("🥇-5th $20, 1st $30") == [(1, 5, money(20)), (1, 1, money(30))]
    for text in ("🥈 1st $50", "🥇🥈 $50", "🏅 $50", "🥇 #10 $5", "🥇 21st $5"):
        refused(text)


# ------------------------------------------------------------------ what's wrong with a prize

# Lines that can't count, by the sentence the leader gets.
NO_AMOUNT = (
    '{} has no amount with a currency. Write one after each place, like "1st $50", or after a range, like '
    '"5th-10th $10".'
)
NO_PLACE = (
    'Can\'t find a place and its prize in {}. Write the place first, like "1st $50", "5th-10th $10" or '
    '"1st: Gold Pass", or leave the line out.'
)
SEVERAL = (
    '{} has more than one place or prize. Write each place with its own prize, like "1st $50, 2nd $40", or a '
    'range where each player gets the same, like "5th-10th $10".'
)
NOT_MONEY = (
    'Can\'t read the prize in {}. Money needs $, €, £, USD, EUR or GBP, like "1st $50" or "1st 50 '
    'EUR". Any other prize needs a colon, like "1st: Gold Pass".'
)
NOT_JUST_MONEY = (
    'Can\'t read the prize in {}. Write only the amount, like "1st $1,000" or "1st 10.50 EUR"; the rest can '
    'go in the note. More than money needs a colon and a plus, like "1st: $50 + Gold Pass".'
)
SHARED = '{} doesn\'t say what each player gets. Write the prize of one player, like "5th-10th $10".'
TWO_WAYS = (
    '{} can be read in two ways. Write the place, a colon and the amount without spaces, like "1st: $1000", '
    '"5th-10th: $10.50" or "Top 10: $5".'
)
ZERO = 'The prize in {} is zero. Write an amount, like "1st $50", or leave the line out.'
ORDER = 'The places in {} don\'t count up from 1st. Write the better place first, like "5th-10th $10".'
PAST_50 = "{} goes past 50th place, but a clan has 50 members at most. Global ranks go in the second box."

REFUSED = {
    NO_AMOUNT: (
        "1st 50",
        "1st - 50",
        "5th-10th: 10",
        "1 50",
        "50 1st",
        "25 Top 10",
        "1st",
        "Top 10:",
        "5-10",
        "1st: 50",
    ),
    NO_PLACE: (
        "$50",
        "50€",
        "First place: $50",
        "everyone else $5",
        "Bonus: $5",
        "$10 5-10",
        "50$ 1",
        "5 500 €",
        "11+ $5",
        "Gold Pass: 1st",
        "Clan prizes",
    ),
    SEVERAL: (
        "1st $50 2nd $40",
        "2nd & 3rd $30",
        "1st $50 $40",
        "1 $50, 2 $40",
        "Top 3 $50/$40/$30",
        "$50 1st $40 2nd",
        "$20 1st, 2nd, 3rd",
        "1st $50 / 2nd $40",
    ),
    NOT_MONEY: (
        "1st Gold Pass",
        "1-3 Gold Pass",
        "6th-10th 500 gems",
        "1st 50 euros",
        "1st 50 CHF",
        "1st ₹500",
        "Top 3 a skin",
    ),
    NOT_JUST_MONEY: (
        "1st $50 (PayPal)",
        "1st $1k",
        "1st $1,00,000",
        "1st 0,500 €",
        "1st $25 gift card",
        "2nd USD",
        "1st $50 + Gold Pass",
        "1st: Gold Pass, 500 gems",
        "1st: 50 euros",
        "1st Gold Pass and $20",
        "$50 by PayPal 1st",
    ),
    SHARED: (
        "5th-10th $60 total",
        "5th-10th $60 split",
        "Top 3: 600 gems shared",
        "Top 3: 600 gems to share",
        "Top 3: 600 gems divided",
        "Top 3: 600 gems among them",
        "Top 3: Gold Pass altogether",
        "Top 3: 600 gems combined",
        "$60 between 5th-10th",
    ),
    ZERO: ("1st $0", "5th-10th 0.00 €", "1st: Gold Pass + $0", "$0 1st"),
    ORDER: ("10-5 $10", "10th-5th: Gold Pass", "0 $50", "0-5 $10", "Top 0 $5", "$10 10th-5th", "1-1: $50"),
    PAST_50: ("Top 100 $25", "$25 Top 100", "51st $5", "40-60: Gold Pass", "1-1,000 $5"),
}


def test_a_problem_quotes_the_line_and_says_what_to_write():
    for sentence, lines in REFUSED.items():
        for line in lines:
            assert refused(line) == sentence.format(f'"{line}"'), line


def test_a_problem_with_a_global_rank_shows_how_to_write_one():
    no_place = (
        'Can\'t find a rank and its prize in {}. Write the rank first, like "Top 100 $25" or "Top 10: Gold '
        'Pass", or leave the line out.'
    )
    for line in ("Top 1k $10", "Global top 100 $25", "Under 1000 $10", "T100 $25"):
        assert refused(line, ranks=True) == no_place.format(f'"{line}"'), line
    assert refused("Top 100: 25", ranks=True) == (
        '"Top 100: 25" has no amount with a currency. Write one after each rank, like "Top 100 $25".'
    )


def test_a_line_with_two_readings_is_refused():
    for line in (
        "1 - 5 500 €",  # 1st to 5th: 500, or 1st: 5,500?
        "1-5 100 $",
        "$20 101-250th",
        "Top 2 500 100 €",  # 100 for the top 2,500, or 500,100 for the top 2?
        "1 - 10 000 500$",
        "1. - 2 500,25 EUR per player",  # 1st: 2,500.25, or 1st and 2nd: 500.25?
        "1, 2 500 $",
        "1, 500 $",
        "5-10,10 $",  # 5th to 10th: $10, or 5th: $10.10?
        "5 - 10.50$",
        "1-3,500 $",  # 1st to 3rd: $500, or 1st: $3,500?
        "#1 - 3.500,50 $ each",
        "1. - 5.50 $",
        "1st-3,500$",
        "$10,5-10th",
        "$ 10.5 - 10th",
        "$10,5 to 10th",
        "Top 1-3,500 $",
        "Top 1-5 100 $",
        "Top #3 - 4 100 $",
        "Top 1st - 2 500 $",
        "Top 1st place - 2 500 $",
        "Top rank 1 - 2 500 $",
        "Top 3rd $50",  # the first three, or only the 3rd?
        "top3rd: $50",
        "Top 1,500 $",  # 1st: $500, or the top 1,500 and a missing amount?
        "Top 10,50 €",
        "Top 10.50 €",
        "#1,50 €",
    ):
        assert refused(line, ranks=True) == TWO_WAYS.format(f'"{line}"'), line


def test_a_second_reading_has_to_make_sense():
    # Nobody means the places 2 to 1, 1 to 1 or 500 to 1, or a prize of "00" or "000".
    for text, amount in {
        "1 - 1,500 $": 1500,
        "1st - 1.500 $": 1500,
        "$1,500 - 1st": 1500,
        "1-2,000$": 2000,
        "1 - 50.00 $": 50,
        "$50.00 - 1st place": 50,
        "1-3500$": 3500,
        "1-$3,500": 3500,
        "1: 3,500 $": 3500,
        "3500$-1st": 3500,
    }.items():
        assert prizes(text) == [(1, 1, money(amount))], text
    assert prizes("2 - 1,500 $\n5: 500 $\nTop 10 100 $") == [
        (2, 2, money(1500)),
        (5, 5, money(500)),
        (1, 10, money(100)),
    ]
    assert prizes("Top 10 - 10,50 $\n11-20 - 5,50 $") == [(1, 10, money(10.5)), (11, 20, money(5.5))]
    assert prizes("$10.00 - 5th-10th\n$2.5 - 11th-20th") == [(5, 10, money(10)), (11, 20, money(2.5))]
    for text in ("1-10,000 $5", "1-10 000 $5", "1 to 10 000 5$"):
        assert prizes(text, ranks=True) == [(1, 10_000, money(5))], text


def test_the_problem_is_about_the_part_of_the_line_that_s_wrong():
    line = "1st $50, 2nd $40, 3rd 30, 4th $20, 5th"
    assert refused(line) == NO_AMOUNT.format('"3rd 30"')
    assert refused("$50 1st, $40, $30 3rd") == NO_PLACE.format('"$40"')
    assert refused("1st, 2nd, 3rd: $20") == NO_AMOUNT.format('"1st"')
    assert len(refused("1st: " + "Gold Pass, " * 50)) < 300


def test_a_single_global_rank_above_10_is_probably_a_top():
    for text, top in {
        "11th $5": "Top 11",
        "100 $25": "Top 100",
        "#250: $20": "Top 250",
        "$10 1000th": "Top 1,000",
    }.items():
        sentence = refused(text, ranks=True)
        assert f'"{text}"' in sentence and f'Did you mean "{top}"?' in sentence
        assert prizes(f"{top} $5", ranks=True)
    assert prizes("#1 $500\n10th $5", ranks=True) == [(1, 1, money(500)), (10, 10, money(5))]


def test_a_place_can_only_be_there_once():
    twice = (
        '"1st $50" and "1st $40" are for the same place. Write them as one, like "1st: $50 + Gold Pass", or '
        "leave one out."
    )
    for text in ("1st $50\n1st $40", "1st $50, 1st $40", "1st $50\n2nd $30\n1st $40"):
        assert read_prizes(text, ranks=False).problems == (twice,), text
    for text, same in {
        "1st $50\n1 $50": "the same place.",
        "5th: Gold Pass\n$10 5th": "the same place.",
        "Top 10 $10\n1-10 $5": "the same places.",
        "Top 100 $5\n1st-100th $5": "the same places.",
    }.items():
        read = read_prizes(text, ranks=True)
        assert len(read.brackets) == 1 and same in read.problems[0], text


def test_ranges_can_t_partly_overlap():
    read = read_prizes("5-10 $10\n10-20 $5\n21-30 $1", ranks=False)
    assert [(b.first, b.last) for b in read.brackets] == [(5, 10), (21, 30)]
    assert read.problems == (
        '"5-10 $10" and "10-20 $5" overlap. Write ranges that don\'t share a place, like "5th-10th $10" and '
        '"11th-20th $5".',
    )
    for text in ("Top 100 $25\n100-250 $20", "4-8 $20\n1-5 $30", "1-5 $30, 3rd-7th $20"):
        assert "overlap" in read_prizes(text, ranks=True).problems[0], text
    # One inside the other is fine: the innermost counts.
    for text, places in {
        "Top 10 $10\n1st $50\n9-10 $5": [(1, 10), (1, 1), (9, 10)],
        "2nd $40\n1-3 $20\n1-5 $10": [(2, 2), (1, 3), (1, 5)],
        "5-10 $10\n11-20 $5\n1-4 $20": [(5, 10), (11, 20), (1, 4)],
    }.items():
        assert [(first, last) for first, last, _ in prizes(text)] == places, text


def test_a_refused_line_takes_no_places():
    read = read_prizes("1st $50, 2nd 40\n1st $60\n2nd $40", ranks=False)
    assert [(b.first, *b.prize) for b in read.brackets] == [(1, money(60)), (2, money(40))]
    assert len(read.problems) == 1


def test_the_boxes_differ_only_in_their_last_place():
    assert prizes("50th $5\nTop 50 $1") == [(50, 50, money(5)), (1, 50, money(1))]
    assert prizes("$25 Top 100, $20 Top 250", ranks=True) == [(1, 100, money(25)), (1, 250, money(20))]
    assert prizes("$50 1st, $10 5th-10th", ranks=True) == prizes("$50 1st, $10 5th-10th")


def test_what_a_problem_says_to_write_can_be_read():
    checked = 0
    for lines in REFUSED.values():
        for line in lines:
            for example in re.findall(r'"([^"]+)"', refused(line).replace(f'"{line}"', "")):
                assert prizes(example), (line, example)
                checked += 1
    assert checked > 50


def test_a_long_run_of_digits_does_not_hold_up_the_bot():
    started = time.perf_counter()
    for text in ("1" * 4000, "$" + "1" * 4000, "1st: " + "1" * 4000, "1" * 4000 + "$ 1st"):
        read_prizes(text, ranks=True)
    assert time.perf_counter() - started < 0.5  # it took seconds when each digit was tried as a start


# ------------------------------------------------------------------ generated lines


def ordinal(n):
    return f"{n}{'th' if n in (11, 12, 13) else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def random_prizes(rnd, ranks):
    """Prizes for places that don't clash, as :func:`prizes` gives them."""
    steps = (1, 10, 100, 250, 1000, 2500, 10_000) if ranks else (1, 2, 3, 4, 5, 10, 15, 25, 50)
    from_first = rnd.random() < 0.3  # Top 10, Top 25 rather than 1-10, 11-25
    meant, first = [], 1
    for last in sorted(rnd.sample(steps, rnd.choice((1, 1, 1, 1, 2, 3, 5)))):
        amount = rnd.choice((1, 5, 10, 25, 50, 100, 200, 300, 500, 1000, 1500, 12_500))
        amount += rnd.choice((0, 0, 0, 0.5, 0.05))
        parts = [money(amount, rnd.choice("$$€£")) for _ in range(rnd.choice((1, 1, 1, 1, 2)))]
        if rnd.random() < 0.2:
            parts[-1] = thing(rnd.choice(("Gold Pass", "500 gems", "2 Gold Passes", "1 month of Nitro")))
        meant.append((1 if from_first else first, last, *parts))
        first = last + 1
    return meant


def random_line(rnd, meant):
    """``meant`` as a leader could write it, the same way all along the line. Some ways are clear, some can
    be read in two ways and some just aren't supported."""
    pick = rnd.choice
    grouping, decimal = pick(((",", "."), (".", ","), ("", "."), ("", ","), (" ", ",")))
    sign_first, code, gap = pick((True, False)), pick((True, False, False)), pick(("", "", " "))
    single = pick(("{0}{1}", "{0}{1}", "{0}{1} place", "{0}", "#{0}", "{0}.", "{0})", "Place {0}", "{4}"))
    span = pick(
        ("{0}{1}-{2}{3}", "{0}-{2}", "{0}-{2}{3}", "{0} - {2}", "{0} to {2}", "#{0}–#{2}", "Top {0}-{2}")
        + ("{0} ~ {2}", "{0}{1}~{2}{3}", "{0}{1} → {2}", "{0} 🏆 {2}", "{0}{1} {2}{3}", "{0} {2}", "{4}-{5}")
    )
    medal = pick((None, None, None, "{6}", "{6}", "{6} {0}", "{6} {0}.", "{0}. {6}"))
    top = pick((True, False))
    plus, each = pick((" + ", "+", " and ")), pick(("", "", " each", " per player"))
    prize_first = pick((True, False))
    between = pick(
        (" ", " ", ": ", " - ", " = ", *((" for ", " for the ") if prize_first else (":", "-", "")))
        + (" → ", " 🏆 ", " * ", " ~ ")
    )

    def number(n):
        return f"{n:,}".replace(",", grouping)

    def part(p):
        if p.text:
            return p.text
        cents = f"{decimal}{p.cents % 100:02}" if p.cents % 100 else ""
        sign = {"€": "EUR", "£": "GBP"}.get(p.unit, p.unit) if code else p.unit
        both = [sign, number(p.cents // 100) + cents]
        return gap.join(both if sign_first else reversed(both))

    def keycaps(n):
        return "".join(digit + "\ufe0f\u20e3" for digit in str(n))

    def place(first, last):
        if first == 1 < last and top:
            return f"Top {number(last)}"
        way = medal if medal and last <= 3 and first == last else single if first == last else span
        both = [(number(n), ordinal(n)[-2:]) for n in (first, last)]
        return way.format(*both[0], *both[1], keycaps(first), keycaps(last), "🥇🥈🥉"[min(first, 3) - 1])

    written = []
    for first, last, *parts in meant:
        prize = plus.join(map(part, parts)) + (each if first < last else "")
        both = [place(first, last), prize]
        # "1" and "50$" with nothing between them would be another line: 150$.
        then = between or ("" if prize[0] in "$€£" or both[0][-1] == "\u20e3" else " ")
        written.append(then.join(reversed(both) if prize_first else both))
    line = pick((", ", ", ", ",", "; ", " ", " / ", " and ")).join(written)
    before, after = pick(("", "", "", "- ", "• ", "**", "🏆 ")), pick(("", "", "", ".", "!", "**", " 🎉"))
    return before + line + after


def read_as_meant(rnd):
    """Whether a random line is read; it fails when it's read as something else than was meant."""
    ranks = rnd.random() < 0.3
    meant = random_prizes(rnd, ranks)
    line = random_line(rnd, meant)
    read = read_prizes(line, ranks=ranks)
    if read.problems:
        assert not read.brackets and len(read.problems) == 1, line
        return False
    assert [(b.first, b.last, *b.prize) for b in read.brackets] == meant, line
    return True


def test_no_generated_line_is_read_as_something_else():
    rnd = random.Random(7)
    read = sum(read_as_meant(rnd) for _ in range(4000))
    assert read > 1000  # it isn't safe because it refuses everything
