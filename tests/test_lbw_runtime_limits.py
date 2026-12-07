"""The runtime at its limits, driven from C: string counts and references that carts rarely reach, since their
strings mostly come from constants and per-site caches."""
import subprocess
from pathlib import Path


def run_c(body: str, tmp_path: Path, runtime) -> subprocess.CompletedProcess:
    source = tmp_path / "main.c"
    source.write_text('#include <stdio.h>\n#include "rt.h"\n#include "builtins.h"\n'
                      'uint8_t rt_peek(uint16_t addr) { (void)addr; return 0; }\n'
                      "int main(void) {\n    setvbuf(stdout, NULL, _IONBF, 0);\n"
                      # strings and closures start with a cart's, here those of a cart that has none
                      "    rt_register_cart_strs(\"\", (const uint16_t[]){0}, 0, NULL);\n"
                      "    rt_register_closures(RT_RUNTIME_CLOSURES);\n" + body + "\n    return 0;\n}\n")
    return runtime.run(runtime.build([source], tmp_path / "main"))


# the intern table grows past 0x8000 slots (from about 24600 strings), which once wrapped its 16-bit capacity to 0,
# and is rebuilt at what the live strings need when many are freed
def test_intern_table_grows_past_16_bits(tmp_path, runtime):
    run = run_c("""
    static rt_value held[30000];
    char text[8];
    for (uint32_t i = 0; i < 30000; i++) {
        uint16_t len = snprintf(text, sizeof(text), "s%u", i);
        held[i] = rt_str_new((const uint8_t*)text, len);
    }
    for (uint32_t i = 0; i < 30000; i += 2) rt_decref(held[i]);
    for (uint32_t i = 0; i < 30000; i += 2) {
        uint16_t len = snprintf(text, sizeof(text), "r%u", i);
        held[i] = rt_str_new((const uint8_t*)text, len);
    }
    printf("%.*s\\n", rt_str_len(held[29999]), rt_str_data(held[29999]));
    """, tmp_path, runtime)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout == "s29999\n"


# re-interning the same text counts a reference like any other, so its count can't silently wrap
def test_reinterned_string_references_are_checked(tmp_path, runtime):
    run = run_c("""
    for (uint32_t i = 0; i < 65600; i++) rt_str_new((const uint8_t*)"ab", 2);
    printf("held\\n");
    """, tmp_path, runtime)
    assert run.returncode != 0
    assert run.stdout == "runtime error: string reference count overflow\n"
