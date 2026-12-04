-- the values pico-8 gives these glyphs: fill patterns carry 0.5, the bit that leaves the gaps transparent
function main()
    printh(tostr(▒, true))
    printh(tostr(█, true))
    printh(tostr(✽, true))
    printh(tostr(❎, true))
    printh(tostr(⬅️, true))
    return 0
end
