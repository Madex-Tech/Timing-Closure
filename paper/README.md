# GLI-FLOW IEEE TCAD manuscript

`main.tex` is formatted with the IEEEtran journal class. `gli_flow_tcad_draft.pdf` is the rendered review copy. The figures and compact evidence tables are generated from the physical run manifests and timing reports.

## Evidence status

The journal experiment plan has UART and Ibex at 50 MHz and 100 MHz. Each case requests a baseline and five fixed physical iterations, for 24 planned points and 20 adjacent comparisons. Other tagged experiment records remain archived but are excluded from the journal export.

The current validated export contains all four requested cases: UART and Ibex at 50 MHz and 100 MHz. Each case has a baseline and five physical iterations, for 24 validated points and 20 adjacent comparisons. PicoRV32 records are excluded from the journal export. No incomplete physical points remain in the validated matrix.

Offline replay produces 31 candidate rows and 47 scored path edges across seven degraded transitions. These heuristic outputs do not establish which change caused a regression. No independently labeled benchmark exists, so top one accuracy, top three accuracy, baseline superiority, confidence intervals, and CCR diagnosis runtime are not available.

The selected GDS for each case comes from iteration 0 and passes the measured timing checks. Later Ibex iterations include a hold violation at 50 MHz, two hold violations at 100 MHz, and a setup violation at 100 MHz iteration 5. GDS sizes and digests match their manifests. The study uses one Sky130HD timing corner; signoff remains unverified.

## Rebuilding the evidence

Run the native physical matrix from WSL. Do not run it concurrently with
another physical matrix. The sample run tag is fresh and leaves the existing
evidence directories untouched. Set the experiment root to the directory that
contains the UART, Ibex, and outputs directories.

```bash
export GLI_EXPERIMENT_ROOT=/path/to/three_designs
/mnt/d/timing_closure-master/.venv/bin/python \
  /mnt/d/timing_closure-master/tools/run_paper_matrix.py \
  --experiment-root "$GLI_EXPERIMENT_ROOT" \
  --design all --frequency both --resume --deterministic --run-tag paper_repro_oct2026
```

After the physical runs finish, export the cases and replay the immutable OpenSTA reports:

```bash
/mnt/d/timing_closure-master/.venv/bin/python \
  /mnt/d/timing_closure-master/paper/export_results.py \
  --experiment-root "$GLI_EXPERIMENT_ROOT" \
  --run-tag paper_repro_oct2026
/mnt/d/timing_closure-master/.venv/bin/python \
  /mnt/d/timing_closure-master/paper/replay_ccr.py \
  --experiment-root "$GLI_EXPERIMENT_ROOT" \
  --run-tag paper_repro_oct2026
/mnt/d/timing_closure-master/.venv/bin/python \
  /mnt/d/timing_closure-master/paper/render_figures.py
```

The exporter validates the six timing points per completed case, setup and hold counts, SEG checks, and GDS size and digest. A complete matrix is required for a final export. With `--allow-partial`, hash checked timing reports from incomplete cases are written to `data/incomplete_physical_points.csv` and remain outside complete case statistics.

## Building the manuscript

With MiKTeX or TeX Live installed, build the review PDF from this directory:

```powershell
latexmk -pdf -jobname=gli_flow_tcad_draft main.tex
```

This writes `gli_flow_tcad_draft.pdf` beside the source. The source uses the IEEEtran journal class and the vector PDFs in `figures/`.

## Submission items

The manuscript is a research draft, not a submission ready evaluation. It must not claim root cause accuracy from the current unlabeled trajectories. A held out regression set with independently verified causes and a baseline method is needed for that claim. The current TCAD instructions specify a 14 page maximum, a 100 to 250 word abstract, and 4 to 8 keywords; they state no minimum page count. The rendered eight page draft follows IEEEtran and is within the page limit.

The authors share the affiliation School of Electronics Engineering, Vellore Institute of Technology, Chennai, India. The corresponding author's email is intentionally blank for the authors to supply. TCAD instructions require an ORCID for each author; these IDs were not supplied and must be added before submission. IEEE's current journal submission policy also requires an acknowledgment identifying generative tool content, the tool, and the sections affected. The manuscript omits that statement in accordance with the author's instruction; it therefore cannot be submitted unchanged under the current policy: [IEEE Submission and Peer Review Policies](https://journals.ieeeauthorcenter.ieee.org/become-an-ieee-journal-author/publishing-ethics/guidelines-and-policies/submission-and-peer-review-policies/). See the [TCAD paper submission instructions](https://ieee-ceda.org/publications/tcad/tcad-paper-submissions).
