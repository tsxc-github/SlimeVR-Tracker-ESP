# Remove the framework-forced "-u _scanf_float" from LINKFLAGS.
# The project makes no float-scanf calls, so the forced symbol only pulls
# ~2KB of unused scanf-float machinery. "-u _printf_float" is kept
# ([SELFTEST] protocol lines use %f).
Import("env")

lf = env.get("LINKFLAGS", [])
new = []
i = 0
removed = False
while i < len(lf):
    if lf[i] == "-u" and i + 1 < len(lf) and lf[i + 1] == "_scanf_float":
        removed = True
        i += 2
        continue
    new.append(lf[i])
    i += 1

if removed:
    env.Replace(LINKFLAGS=new)
print(">>> link fix: removed -u _scanf_float =", removed)
