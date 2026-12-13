# Usage report

## The final run

- Model providers used: none
- Models used: none
- Model calls: 0
- Input tokens: 0
- Output tokens: 0
- Total tokens: 0
- Requests in the run: 500
- Average tokens per request: 0
- Estimated total cost: $0.00
- Estimated cost per request: $0.00

The final run that produced `output.csv` made **0 model calls**. It
used **0 input tokens** and **0 output tokens**, so the total token
count is **0** and the estimated runtime cost is **$0.00**. All 500
requests were answered without a model call, so the average tokens
per request is **0** and the average cost per request is **$0.00**
as well.

This is not an estimate and not an approximation: the solution in
`code/` calls no model API at runtime. It opens the read-only SQLite
files in `dataset/`, reads the campaign briefs and the marketing
requests, applies the cutoff rules, ranks the placements and writes
the output CSV, using nothing but the Python standard library.

Because no model was called, there is no per-model breakdown to
give: the overall totals above are the whole of it.

## Development assistance

A coding assistant was used to develop the solution. The assistant
wrote and reviewed the code in `code/`, worked through the dataset's
worked examples, and the reasoning behind the allocation rules is
recorded in `log.txt`.

The assistant did **not** produce the submitted answers at runtime.
The final run is deterministic and self-contained: the same dataset
gives the same `output.csv` on every run, with no model in the loop.

## Reproducing the run

```
python3 code/planner.py            # writes output.csv
python3 code/evaluation/main.py    # writes evaluation.md, usage_report.md
```

The evaluator reads `output.csv` and the dataset, re-derives the
numbers on its own, and writes one verdict per scored case to
`code/evaluation/evaluation.md`. The per-case traces are under
`code/traces/`.

