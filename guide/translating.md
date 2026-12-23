---
description: "Help translate NetSpeedTray: the translation thread, how locale files work, and how to send a fix."
---

# Translating

NetSpeedTray's interface is in 17 languages: English, Korean, French, German, Russian, Spanish, Dutch,
Polish, Slovenian, Japanese, Simplified Chinese, Traditional Chinese, Hebrew (right-to-left), Turkish,
Italian, Hungarian and Bengali. Most of them come from people who use it. Bengali uses Bengali digits for
dates and option lists (live numbers stay Western), and the Monitor graphs are drawn in Bengali.

## Thank you

| Language | Locale | Translator |
|---|---|---|
| Korean | `ko_KR` | [@VenusGirl](https://github.com/VenusGirl) |
| Dutch | `nl_NL` | [@CMTriX](https://github.com/CMTriX) |
| Russian | `ru_RU` | [@ZeoNish](https://github.com/ZeoNish) |
| Slovenian | `sl_SI` | [@anderlli0053](https://github.com/anderlli0053) (Andrew Poženel) |
| Polish | `pl_PL` | FadeMind |
| French | `fr_FR` | [@logounet](https://github.com/logounet) |
| Japanese | `ja_JP` | [@coolvitto](https://github.com/coolvitto) |
| Simplified Chinese | `zh_CN` | [@RainThings](https://github.com/RainThings) |
| Traditional Chinese | `zh_TW` | [@raylolhue](https://github.com/raylolhue), [@in2002-tw](https://github.com/in2002-tw), [@tony8077616](https://github.com/tony8077616) |
| Turkish | `tr_TR` | [@lezgintekay](https://github.com/lezgintekay) - ongoing maintainer |
| Italian | `it_IT` | [@parmacvn-beep](https://github.com/parmacvn-beep) (Mirko) |
| Hungarian | `hu_HU` | [@cscsanaki](https://github.com/cscsanaki) |
| Bengali | `bn_BD` | [@Askeleid](https://github.com/Askeleid) |
| Hebrew (RTL) | `he_IL` | [@rami123](https://github.com/rami123) - **native-speaker review welcome** |
| German | `de_DE` | Maintainer - **native-speaker review welcome** |
| Spanish | `es_ES` | Maintainer - **native-speaker review welcome** |

If you use NetSpeedTray in your language, give them a star and a thank-you. The full credits, with each
translator's first pull request, are in
[TRANSLATORS.md](https://github.com/erez-c137/NetSpeedTray/blob/main/TRANSLATORS.md).

## Helping out

Even one-line phrasing corrections are valuable.

- **The easy way:** reply on the [translation thread (#680)](https://github.com/erez-c137/NetSpeedTray/issues/680).
  When a batch of new or changed strings lands, I post them there, per language.
- **As a pull request:** each language is one JSON file in
  [`src/netspeedtray/constants/locales/`](https://github.com/erez-c137/NetSpeedTray/tree/main/src/netspeedtray/constants/locales).
  `en_US.json` is the source of truth, and every file keeps the same keys in the same order, so the same
  line number is the same key in every file.

A few rules the tests enforce:

- Keep every key that's in `en_US.json`.
- Keep placeholders like `{file_path}` or `{error}` exactly as they are - dropping one or inventing a new
  one would crash the app. (Grammar helpers like `{plural}` can go if your language doesn't need them.)
- New strings from a feature are first machine-drafted, so nobody's interface shows English. Those drafts
  aren't credited to the translators above, and corrections are very welcome.

How to find what's new for your language, and how to add a whole new language, are in
[TRANSLATORS.md](https://github.com/erez-c137/NetSpeedTray/blob/main/TRANSLATORS.md#how-translation-works-in-netspeedtray).
