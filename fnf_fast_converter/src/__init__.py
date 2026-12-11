"""
fnf_fast_converter - High-Speed Native Rock Band CON to Clone Hero Converter
"""

__version__ = "2.0.0"

try:
    from .stfs import STFSPackage, STFSError, STFSEntry, STFSHeader
except ImportError:
    pass

try:
    from .mogg import (
        MOGGDemuxer,
        MOGGHeader,
        AudioStem,
        parse_mogg_header,
        decode_mogg_pcm,
        mix_and_slice_channels,
        encode_vorbis_stem,
        canonical_stem_name,
    )
except ImportError:
    pass

try:
    from .dta import parse_dta, map_difficulty_rank, extract_dta_metadata
except ImportError:
    pass

try:
    from .image import decode_png_xbox, make_png_raw, clean_white_dot_artifacts, clean_white_dots_array, repair_album_file
except ImportError:
    pass

try:
    from .ini import generate_song_ini, ensure_ini_icon
except ImportError:
    pass

try:
    from .pipeline import (
        convert_con_to_song_folder,
        is_valid_converted_song,
        sanitize_folder_name,
        BatchConverter,
        BatchConversionProgress,
        BatchConversionStats,
    )
except ImportError:
    pass

try:
    from .github_source import (
        DEFAULT_GITHUB_REPO_URL,
        GitHubRepoRef,
        GitHubSongEntry,
        ExistingSongIndex,
        GitHubSyncPlan,
        GitHubBatchConverter,
        DownloadCancelledError,
        parse_github_repo_url,
        scan_existing_output_songs,
        fetch_github_repo_songs,
        plan_github_sync,
        download_github_con_bytes,
    )
except ImportError:
    pass
