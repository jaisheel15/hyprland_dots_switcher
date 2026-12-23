-- A deliberately plain "other dots" profile, used to test switching in the nested preview.
-- Thick orange borders and big gaps so it's obvious at a glance which profile is live.
hl.monitor({ output = "", mode = "preferred", position = "auto", scale = 1 })

hl.config({
    general = {
        gaps_in = 12,
        gaps_out = 24,
        border_size = 6,
        col = { active_border = "0xffff8800", inactive_border = "0xff444444" },
    },
    decoration = { rounding = 0 },
    misc = { force_default_wallpaper = 0 },
})

hl.bind("ALT + Return", hl.dsp.exec_cmd("foot"))
