# Private URL: viditeľné tlačidlo na ballot + priemerované body

## Prečo
Na mobile väčšina ľudí neotvorí svoj ballot cez private URL, lebo stĺpec „Zobraziť ballot“ je posledný a schovaný za horizontálnym scrollom, a navyše vyzerá ako obyčajný text. Pri `adjudicator_weighting = weighted-to-three` tabuľka ukazuje vážený súčet bodov (60) namiesto priemeru (20), ktorý je v poradí rečníkov.

## Ciele
- Odkaz na ballot viditeľný na mobile bez scrollovania, na tímovej aj rozhodcovskej private URL.
- Odkaz vyzerá jasne ako tlačidlo.
- Pri weighted-to-three ukazovať v stĺpci „Rečnícke body“ rovnaké hodnoty ako poradie rečníkov (súčet / `votes_possible`).

## Mimo rozsahu
- Admin a verejné stránky tímu: stĺpec tam ostáva na konci a ako odkaz.
- Samotná stránka ballotu (scoresheet): ukazuje hárky jednotlivých rozhodcov, tie už sú na škále jedného rozhodcu.
- Zmeny vo Vue komponentoch tabuľky.

## Prístupy
1. **Ballot ako druhý stĺpec, hneď za súperom/kolom.** Zvolené: najmenšia zmena a na mobile viditeľné hneď.
2. Klikateľný súper ako odkaz na ballot. Tabuľka by bola čistejšia, ale nie je zrejmé, že sa dá kliknúť, a byes aj „bez bodov“ treba riešiť zvlášť.

## Návrh
- `participants/tables.py`:
  - `TeamDebateTable`: na private URL pridať ballot stĺpec hneď za stĺpec so súperom, nie na konci.
  - `AdjudicatorDebateTable`: na private URL pridať ballot stĺpec hneď za stĺpec kola, nie na konci.
  - `add_speaker_scores_column`: pri weighted-to-three deliť `ss.score / ts.votes_possible` (ak chýba alebo je 0, deliť 1), v texte aj v tooltipe.
- `utils/tables.py`: v private-URL vetvách ballot stĺpca (`add_speaker_debate_ballot_link_column` a private vetva `add_debate_ballot_link_column`) dať do textu odkazu `<span class="btn btn-primary btn-sm">Zobraziť ballot</span>` a do bunky `no-wrap`. Bunka vkladá text ako HTML (`CellContent.vue`), takže Vue sa nemení a nie je treba prestavať assets.
- Testy: pri weighted-to-three tabuľka ukáže namiesto 60 hodnotu 20; na private URL je ballot stĺpec druhý.

## Nechávam na implementáciu
- Poradie ostatných stĺpcov sa nemení.
