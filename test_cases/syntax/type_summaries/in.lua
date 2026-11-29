-- only called directly, always with numbers
function scale(v, k) return v * k end
-- called directly with numbers, and also handed out as a value and called with a string
function show(x) return x .. "!" end
-- one call passes nothing for b
function sum(a, b) if b == nil then return a end return a + b end
function length(x, y) return sqrt(x * x + y * y) end

function apply(f, v) return f(v) end

function main()
	printh(scale(3, 4))
	printh(show(1))
	printh(apply(show, "hi"))
	printh(sum(5))
	printh(sum(5, 6))
	-- a result type flowing on into arithmetic
	local d = length(3, 4) + 1
	printh(d)
	return 0
end
