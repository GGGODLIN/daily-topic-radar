# shellcheck shell=bash
ccsi_skip_notice() {
  printf '%s\n' "$1" | awk '
    /^ccsi: source unavailable: / {
      sub(/^ccsi: source unavailable: /, "")
      if (length($0)) sources = sources (sources == "" ? "" : "、") $0
    }
    END {
      print "SD 卡不在，本週跳過：" (sources == "" ? "ccsi 未列出不在的來源" : sources)
    }
  '
}
