from hunter.sources import flru, kwork, tgchannel

SOURCES = {"flru": flru.fetch, "tgchannel": tgchannel.fetch, "kwork": kwork.fetch}
# these run only with an explicit `enabled = true`, a bare [sources.<name>] block is not enough
OFF_BY_DEFAULT = {"kwork"}
