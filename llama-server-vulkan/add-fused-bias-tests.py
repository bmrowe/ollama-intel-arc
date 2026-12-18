#!/usr/bin/env python3
"""Add vision-encoder-sized MUL_MAT + bias test cases to test-backend-ops.

The fused matmul + bias store is in intel-alchemist-coopmat.patch; its test cases
live here instead, because upstream moved them between files (#35075 split
tests/test-backend-ops.cpp into tests/test-backend-ops/*.cpp) and the build can
check out a llama.cpp from either side of that split.

Usage: add-fused-bias-tests.py <llama.cpp checkout>
"""
import pathlib
import sys

CANDIDATES = ("tests/test-backend-ops/fusion.cpp", "tests/test-backend-ops.cpp")
ANCHOR = (
    "            test_cases.emplace_back(new test_mul_mat_add(type_a, 2048, n, 2048, MUL_MAT_ADD_B_INPLACE));\n"
    "        }\n"
)
MARKER = "// vision-encoder-sized matmul + bias (fused into the matmul store on Vulkan)"
CASES = f"""\
        {MARKER}
        if (n == 2) {{
            const struct {{ int64_t m, n, k; }} shapes[] = {{{{1024, 1024, 1024}}, {{4096, 1024, 1024}}, {{1024, 1024, 4096}}, {{3072, 257, 1024}}, {{1000, 33, 5120}}}};
            for (ggml_type type_a : {{GGML_TYPE_F16, GGML_TYPE_F32}}) {{
                for (const auto & s : shapes) {{
                    test_cases.emplace_back(new test_mul_mat_add(type_a, s.m, s.n, s.k, MUL_MAT_ADD_ROW));
                    test_cases.emplace_back(new test_mul_mat_add(type_a, s.m, s.n, s.k, MUL_MAT_ADD_MM_RES));
                }}
            }}
        }}
"""


def main() -> int:
    root = pathlib.Path(sys.argv[1])
    hits = []
    for rel in CANDIDATES:
        path = root / rel
        if path.is_file():
            text = path.read_text()
            if MARKER in text:
                print(f"{rel}: fused-bias cases already present")
                return 0
            if text.count(ANCHOR):
                hits.append((path, text))
    if len(hits) != 1 or hits[0][1].count(ANCHOR) != 1:
        print(f"error: expected the MUL_MAT_ADD_B_INPLACE anchor exactly once in {CANDIDATES}", file=sys.stderr)
        return 1
    path, text = hits[0]
    path.write_text(text.replace(ANCHOR, ANCHOR + CASES))
    print(f"{path.relative_to(root)}: added fused-bias cases")
    return 0


if __name__ == "__main__":
    sys.exit(main())
