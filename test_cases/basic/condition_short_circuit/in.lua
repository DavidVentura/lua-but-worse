function t(name) printh(name) return true end
function f(name) printh(name) return false end

function main()
	-- the right operand of and/or in a condition only runs when it decides the result, left to right
	if f("a1") and t("NOT a2") then printh("NOT a") end
	if t("b1") and f("b2") then printh("NOT b") end
	if t("c1") or t("NOT c2") then printh("c") end
	if f("d1") or t("d2") then printh("d") end
	if f("e1") and t("NOT e2") or t("e3") then printh("e") end
	if t("g1") and (f("g2") or t("g3")) then printh("g") end
	if not (t("h1") and f("h2")) then printh("h") end
	while f("w1") and t("NOT w2") do end
	local n = 0
	repeat n += 1 until t("r1") or t("NOT r2")
	return 0
end
