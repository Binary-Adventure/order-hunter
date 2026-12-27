from functools import partial

from hunter.sources import flru, kwork, tgchannel

# sources that share the tgchannel parser; cycle fetches them per channel
TG_SOURCES = {"tgchannel", "tgchannel_en"}
SOURCES = {
    "flru": flru.fetch,
    "tgchannel": tgchannel.fetch,
    "tgchannel_en": partial(tgchannel.fetch, source="tgchannel_en"),
    "kwork": kwork.fetch,
}
# these run only with an explicit `enabled = true`, a bare [sources.<name>] block is not enough
OFF_BY_DEFAULT = {"kwork", "tgchannel_en"}
