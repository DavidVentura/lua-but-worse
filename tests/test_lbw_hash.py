"""Where keys land in a table's hash part, driven from C with the runtime's own source included, so the test can
see each key's home slot and where probing put it."""
import subprocess

import pytest

KEYS = {
    "integers": "RT_NUM_BITS((1000 + i) << 16)",
    "negative integers": "RT_NUM_BITS(~i << 16)",
    "grid cells": "RT_NUM_BITS((1000 + i % 32 + i / 32 * 128) << 16)",
    "eighths": "RT_NUM_BITS((8000 + i) << 13)",
    "strings": "string_key(i)",
    "tables": "rt_table_new(0, 0)",
}


@pytest.mark.parametrize("kind", KEYS)
def test_keys_spread_over_the_hash_part(kind, tmp_path, runtime):
    source = tmp_path / "main.c"
    source.write_text('#include <stdio.h>\n#include "rt.c"\n'
                      "uint8_t rt_peek(uint16_t addr) { (void)addr; return 0; }\n"
                      "static rt_value string_key(uint32_t i) {\n"
                      "    char text[8];\n"
                      "    return rt_str_new((const uint8_t*)text, snprintf(text, sizeof(text), \"k%u\", i));\n"
                      "}\n"
                      "int main(void) {\n"
                      # strings start with a cart's constants, here those of a cart that has none
                      "    rt_register_cart_strs(\"\", (const uint16_t[]){0}, 0, NULL);\n"
                      "    rt_value t = rt_table_new(0, 0);\n"
                      "    static rt_value keys[1000];\n"
                      "    for (uint32_t i = 0; i < 1000; i++) {\n"
                      f"        keys[i] = {KEYS[kind]};\n"
                      "        rt_setindex(t, keys[i], RT_NUM_BITS(1));\n"
                      "    }\n"
                      "    const rt_table_parts* parts = table_read_parts(tab(t));\n"
                      "    uint32_t displaced = 0;\n"
                      "    for (uint32_t i = 0; i < 1000; i++) {\n"
                      "        uint16_t at = hash_find(tab(t), keys[i]) - parts->hash;\n"
                      "        displaced += (at - hash_home(keys[i], parts->hash_cap)) & (parts->hash_cap - 1);\n"
                      "    }\n"
                      "    printf(\"%u\\n\", displaced);\n"
                      "    return 0;\n"
                      "}\n")
    exe = tmp_path / "main"
    objects = [str(o) for o in runtime.objects if o.stem != "rt"]
    subprocess.run([*runtime.compile, str(source), *objects, "-lm", "-o", str(exe)], check=True, capture_output=True,
                   text=True)
    run = runtime.run(exe)
    assert run.returncode == 0, run.stdout + run.stderr
    # keys that all started from one slot would be displaced by about half their number each
    assert int(run.stdout) < 500
