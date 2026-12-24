# Program 1 Phase 0 — Audited 17-Sheet & 14-Defect Specification

Target reference workbook: `12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm` (7.53 MB, 17 sheets, 58 charts, 101 ActiveX controls, 38 VBA modules).

## 1. The 17 Worksheets & Key Anchors

1. `Main Menu` — Warning table `V8:Z21` (13 rows: Lake TP, Secchi, Sur Temp, Bot Temp, Bot Oxygen, Stone, Vet's, Haze, Carter, Pioneer, USGS, Collison, NB Dead). Collison stale at `2026-02-04`. Missing upper sites `M 665`, `Reynolds`, `Burnt Mill`.
2. `Import Data` — Row-pointer table `BC1:BI44`; `O29` maps `NewSite4` to `Bilxer Creek`; MMW land-use reference tables in `R10:V47`.
3. `Lake Chemistry` — Volume weights in `C36:E36` (`0.12617987`, `0.85573160`, `0.01808853` -> `12.6% / 85.6% / 1.8%`). Data rows start at `R39`: `B:F` (Date, Sur, Mid, Bot, Vol Wt TP, 742 rows `1990-2026`), `G:I` (NO3, 163 rows), `J:L` (Chl, 555 rows), `M:O` (Secchi ft, 1260 rows), `P:R` (TDP). Chart summary cells `BM1=8.509388`, `BX3=8.523713`, `BS1=#DIV/0!`.
4. `Lake Probe` — 8-depth profiles (`0, 7.5, 15, 30, 45, 60, 75, 90 ft`), ~39,008 real cells inside `r<=5000, c<=30`, plus ~119,596 orphan cells causing 9.7 MB XML bloat (`158,604` total cells). Contains `2026-04-16` vs `Lake Chemistry` `2026-04-15` date mismatch.
5. `Stream Chemistry` — 15 site column pairs starting `R40` (`R39` site names):
   - `(B,C)` Stone (482), `(E,F)` Vet's (285), `(H,I)` Haze (270), `(K,L)` Carter (189), `(N,O)` Pioneer (213), `(Q,R)` USGS (886), `(T,U)` Ind Hill (169), `(W,X)` Dead (857), `(Z,AA)` Collison (73), `(AC,AD)` M 665 (20), `(AF,AG)` Reynolds (21), `(AI,AJ)` Burnt Mill (21), `(AL,AM)` NewSite4/Bilxer Creek (1, serial `46127` = `2026-04-15`), `(AO,AP)` NewSite5 (0), `(AR,AS)` NewSite6 (0).
6. `Stream Probe` — Multi-site DO/Temp/pH/Cond blocks (`R38` headers, `R39+` data). Reynolds (`BJ:BN`) has `BK40:BK59` (20 DO values) misformatted as 1900 Excel dates (`1900-01-10`..`1900-01-12` etc. representing numeric DO values). Stone has `2026-06-10` Cond outlier (`174.8`). Haze missing `2026-12-04` probe.
7. `Flow & Rain Data` — Daily USGS `04126740` & NOAA precipitation (stale at `2025-12-31`).
8. `Flow-Rain-TP Comparison` — 4-day backward MA hydrograph event separator (`Sheet19` VBA `k=0` off-by-one drops first stream sample/yr), frozen 2020 dates, 97 `#REF!` cells (`DS8:DS104`).
9. `Wet Weather TP` — High-flow storm samples (`>25 µg/L`), manual cutoff `2025-06-27`.
10. `Trib Flow Corr` — 14 tributary stage-discharge regressions; 6 `#DIV/0!` cells (`AZ41:AZ43`, `BD41:BD43`); linear OLS for `M 665` predicts negative flow when `Q_USGS < 110.26 cfs`.
11. `Annual Averages` — Annual table `R48:R64` (`2010–2026`), summary rows `R41:R44` (`Min`, `Max`, `Avg`, `SD`). Hardcoded `E43=204.6` (true mean `172.1`) and stray `E38=172.5`; unmonitored zero-padding on Collison (`I64=0`) and NB Ind Hill (`O63=0, O64=0`).
12. `Moving Average` — Configurable N-year moving average; 11 date-misformatted cells (`K134:K144`).
13. `Long-Term Trends` — Multi-decade (`1989–2026`) lake & tributary trends; 2 `#DIV/0!` errors (incl. chart title `AI16`) and 364 `#N/A` display errors.
14. `Watershed Mass Bal` — Sub-basin annual phosphorus retention (`2013–2025`, default `2024`); lacks `M 665`, `Reynolds`, `Burnt Mill`; discontinued `Collison` risks zero-abort.
15. `Lake TP Model` — Dynamic `1940–2070` Canale V9 model (`Septic R=171`). Calibration sum `Q46=SUM(Q47:Q62)` stops at `2023` (excluding `2024–2026` in `Q63:Q65`); 24 `#REF!` errors (`T102:T109`, `Q102:Q109`, `JQ195:JQ202`).
16. `Support` — Bathymetry/hypsography (`82,031,567 m³`), volume weights, sediment release rates (`0.411` oxic, `1.547` anoxic `mg/m²/day`); 24 of 29 workbook defined names contain `#REF!`.
17. `Miscellaneous` — Historical BASINS load-vs-flow & 2003–2013 Rain TP reference archive.

## 2. The 14 Audited Workbook Defects (Must Be Remediated & Logged Deterministically)

1. `DEF-01`: `Stream Probe` Reynolds DO `BK40:BK59` (20 rows formatted as 1900 dates instead of numeric DO mg/L) -> convert Excel serial back to float `mg/L` (`repaired`).
2. `DEF-02`: `Stream Chemistry` `NewSite4` (`Bilxer Creek`, serial `46127`) unformatted date -> parse cleanly as `2026-04-15` and map site alias `NewSite4 -> Bilxer Creek` (`repaired`).
3. `DEF-03`: `Annual Averages` hardcoded `E43=204.6` (true mean `172.1`) and stray `E38=172.5` -> recompute Sediment Release average dynamically from `E48:E64` and ignore stray `E38` (`repaired`).
4. `DEF-04`: `Annual Averages` unmonitored zero-padding on `Collison` (`I64=0`) and `NB Ind Hill` (`O63=0, O64=0`) -> replace `0` with explicit `null` (`nullified`).
5. `DEF-05`: `Lake Chemistry` 39 duplicate 2004 Secchi date rows (`2004-05-05` onward, identical values) -> deduplicate deterministically keeping first canonical observation (`repaired`).
6. `DEF-06`: `Stream Chemistry` 5 exact 13–15 decimal cross-site paste duplicates (`2023-05-31` Stone/Dead & Carter/Pioneer; `2024-01-05` Vet's/Carter; `2024-05-17` Stone/Carter; `2026-12-04` Stone/Burnt Mill `11.471160190911505`) -> flag & quarantine copy for BCD review (`flagged`, `requires_bcd_review=True`).
7. `DEF-07`: `Lake Chemistry` `#DIV/0!` (`BS1`) and `BM1` (`8.5094`) vs `BX3` (`8.5237`) endpoint mismatch + Mean/SD window drift -> compute deterministic canonical annual mean & SD from clean `Vol Wt TP` series (`repaired`).
8. `DEF-08`: `Lake Probe` 9.7 MB XML bloat (~119k orphan cells outside `r<=5000, c<=30`) + `2026-04-16` vs `Lake Chemistry` `2026-04-15` date mismatch -> strip orphan cells and flag 1-day date pairing offset (`stripped` / `flagged`).
9. `DEF-09`: `Stream Probe` `Stone` `2026-06-10` conductivity outlier (`174.8 µS/cm`) & missing `2026-12-04` `Haze` probe -> flag outlier for review & represent missing probe cleanly as `null` (`flagged`).
10. `DEF-10`: `Flow-Rain-TP Comparison` 97 `#REF!` errors (`DS8:DS104`), frozen 2020 dates, and `Sheet19` `k=0` off-by-one bug -> isolate formula errors, document/fix `k=0` indexing offset (`repaired`).
11. `DEF-11`: `Trib Flow Corr` 6 `#DIV/0!` errors (`AZ41:AZ43`, `BD41:BD43`) and negative winter flow predictions for `M 665` when `Q_USGS < 110.26 cfs` -> clamp/flag negative OLS domain and compute non-negative constrained rating parameters (`repaired`).
12. `DEF-12`: `Moving Average` 11 date-misformatted numeric cells (`K134:K144`) -> convert serial back to numeric value (`repaired`).
13. `DEF-13`: `Long-Term Trends` 2 `#DIV/0!` errors (incl. chart title `AI16`) and 364 `#N/A` display errors -> replace error display markers with explicit `null` & clean title metadata (`nullified`).
14. `DEF-14`: `Lake TP Model` calibration sum `Q46=SUM(Q47:Q62)` stopping at `2023` + 24 `#REF!` errors (`T102:T109`, `Q102:Q109`, `JQ195:JQ202`) + `Support` 24/29 `#REF!` defined names -> extend calibration window through latest observed year (`2026+`), strip `#REF!` tail/defined names (`extended`).
