//! Minimal QuickTime MOV writer for intra-only ProRes (ap4h / ap4x).
//!
//! Layout: `[ftyp][wide][mdat][moov]` with moov-at-end. The 8-byte `wide`
//! atom reserves room so that, past 4 GiB, `finish` can rewrite it plus the
//! 8-byte `mdat` header as one 16-byte extended-size `mdat` header without
//! moving sample data (QuickTime's convention). Each sample is its own chunk;
//! chunk offsets go in `stco`, or `co64` when any offset passes 4 GiB. Sample entry is a plain
//! VisualSampleEntry plus an explicit `colr`/`nclc` tag (oxideav docs warn
//! that unknown 4444 colour metadata can break some NLE decoders). The tag
//! codes come from the caller so they match the destination colour space;
//! code 2 means "unspecified" (H.273 / QuickTime).

use std::fs::File;
use std::io::{self, Seek, SeekFrom, Write};
use std::path::Path;

/// QuickTime `compressorname` written into the sample description.
///
/// Neutral on purpose: this encoder is RDD 36 ProRes-compatible.
/// Max 31 bytes.
pub const COMPRESSOR_NAME: &[u8] = b"RDD 36 ProRes-compatible";

/// `colr` / `nclc` codes (H.273 numbering, as QuickTime uses them).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct NclcColor {
    pub primaries: u16,
    pub transfer: u16,
    pub matrix: u16,
}

pub struct ProResMovWriter {
    file: File,
    width: u32,
    height: u32,
    fps_num: u32,
    fps_den: u32,
    fourcc: [u8; 4],
    color: NclcColor,
    /// Absolute file offsets of each sample start.
    sample_offsets: Vec<u64>,
    sample_sizes: Vec<u32>,
    /// Offset of the 8-byte `wide` placeholder right before `mdat`.
    wide_pos: u64,
    /// Offset of the 8-byte `mdat` header (`wide_pos + 8`).
    mdat_size_pos: u64,
    closed: bool,
}

impl ProResMovWriter {
    pub fn create(
        path: &Path,
        width: u32,
        height: u32,
        fps_num: u32,
        fps_den: u32,
        fourcc: [u8; 4],
        color: NclcColor,
    ) -> io::Result<Self> {
        if width == 0 || height == 0 || width > 65535 || height > 65535 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "width/height out of range",
            ));
        }
        if fps_num == 0 || fps_den == 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "fps numerator/denominator must be > 0",
            ));
        }
        if width % 2 != 0 || height % 2 != 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "ProRes requires even width and height",
            ));
        }

        let mut file = File::create(path)?;
        write_ftyp(&mut file)?;

        // 'wide' placeholder, then the mdat header: size patched in finish.
        let wide_pos = file.stream_position()?;
        file.write_all(&8u32.to_be_bytes())?;
        file.write_all(b"wide")?;
        let mdat_size_pos = file.stream_position()?;
        file.write_all(&0u32.to_be_bytes())?;
        file.write_all(b"mdat")?;

        Ok(Self {
            file,
            width,
            height,
            fps_num,
            fps_den,
            fourcc,
            color,
            sample_offsets: Vec::new(),
            sample_sizes: Vec::new(),
            wide_pos,
            mdat_size_pos,
            closed: false,
        })
    }

    pub fn write_sample(&mut self, data: &[u8]) -> io::Result<()> {
        if self.closed {
            return Err(io::Error::new(
                io::ErrorKind::Other,
                "writer already finished",
            ));
        }
        if data.is_empty() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "empty ProRes sample",
            ));
        }
        if data.len() > u32::MAX as usize {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "sample too large for stsz",
            ));
        }
        let off = self.file.stream_position()?;
        self.file.write_all(data)?;
        self.sample_offsets.push(off);
        self.sample_sizes.push(data.len() as u32);
        Ok(())
    }

    pub fn finish(&mut self) -> io::Result<()> {
        if self.closed {
            return Ok(());
        }
        if self.sample_sizes.is_empty() {
            // Allow close after a failed/cancelled job with zero frames.
            self.closed = true;
            return Ok(());
        }

        let mdat_end = self.file.stream_position()?;
        let mdat_size = mdat_end - self.mdat_size_pos;
        if mdat_size <= u32::MAX as u64 {
            self.file.seek(SeekFrom::Start(self.mdat_size_pos))?;
            self.file.write_all(&(mdat_size as u32).to_be_bytes())?;
        } else {
            // Over 4 GiB: turn 'wide' + 'mdat' into one 16-byte extended
            // header (size = 1, type, u64 largesize). Sample data stays put.
            let large_size = mdat_end - self.wide_pos;
            self.file.seek(SeekFrom::Start(self.wide_pos))?;
            self.file.write_all(&1u32.to_be_bytes())?;
            self.file.write_all(b"mdat")?;
            self.file.write_all(&large_size.to_be_bytes())?;
        }
        self.file.seek(SeekFrom::Start(mdat_end))?;

        write_moov(
            &mut self.file,
            self.width,
            self.height,
            self.fps_num,
            self.fps_den,
            self.fourcc,
            self.color,
            &self.sample_offsets,
            &self.sample_sizes,
        )?;
        self.file.flush()?;
        self.closed = true;
        Ok(())
    }
}

impl Drop for ProResMovWriter {
    fn drop(&mut self) {
        let _ = self.finish();
    }
}

fn write_ftyp(w: &mut impl Write) -> io::Result<()> {
    // major=qt  , minor=0, compatible=qt  
    let mut body = Vec::with_capacity(16);
    body.extend_from_slice(b"qt  ");
    body.extend_from_slice(&0u32.to_be_bytes());
    body.extend_from_slice(b"qt  ");
    write_box(w, b"ftyp", &body)
}

fn write_box(w: &mut impl Write, typ: &[u8; 4], body: &[u8]) -> io::Result<()> {
    let size = 8u64 + body.len() as u64;
    if size > u32::MAX as u64 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "box too large",
        ));
    }
    w.write_all(&(size as u32).to_be_bytes())?;
    w.write_all(typ)?;
    w.write_all(body)
}

#[allow(clippy::too_many_arguments)]
fn write_moov(
    w: &mut impl Write,
    width: u32,
    height: u32,
    fps_num: u32,
    fps_den: u32,
    fourcc: [u8; 4],
    color: NclcColor,
    sample_offsets: &[u64],
    sample_sizes: &[u32],
) -> io::Result<()> {
    let n = sample_sizes.len() as u32;
    let timescale = fps_num;
    let duration = n as u64 * u64::from(fps_den);

    let mut moov = Vec::new();
    {
        // mvhd v0
        let mut mvhd = Vec::with_capacity(100);
        mvhd.extend_from_slice(&0u32.to_be_bytes()); // creation
        mvhd.extend_from_slice(&0u32.to_be_bytes()); // modification
        mvhd.extend_from_slice(&timescale.to_be_bytes());
        mvhd.extend_from_slice(&(duration as u32).to_be_bytes());
        mvhd.extend_from_slice(&0x00010000u32.to_be_bytes()); // rate 1.0
        mvhd.extend_from_slice(&0x0100u16.to_be_bytes()); // volume
        mvhd.extend_from_slice(&[0u8; 10]); // reserved
        // unity matrix
        mvhd.extend_from_slice(&0x00010000u32.to_be_bytes());
        mvhd.extend_from_slice(&0u32.to_be_bytes());
        mvhd.extend_from_slice(&0u32.to_be_bytes());
        mvhd.extend_from_slice(&0u32.to_be_bytes());
        mvhd.extend_from_slice(&0x00010000u32.to_be_bytes());
        mvhd.extend_from_slice(&0u32.to_be_bytes());
        mvhd.extend_from_slice(&0u32.to_be_bytes());
        mvhd.extend_from_slice(&0u32.to_be_bytes());
        mvhd.extend_from_slice(&0x40000000u32.to_be_bytes());
        mvhd.extend_from_slice(&[0u8; 24]); // pre_defined
        mvhd.extend_from_slice(&2u32.to_be_bytes()); // next_track_ID
        append_full_box(&mut moov, b"mvhd", 0, 0, &mvhd);
    }

    let mut trak = Vec::new();
    {
        // tkhd v0, flags=0x000003 (enabled + in movie)
        let mut tkhd = Vec::with_capacity(84);
        tkhd.extend_from_slice(&0u32.to_be_bytes());
        tkhd.extend_from_slice(&0u32.to_be_bytes());
        tkhd.extend_from_slice(&1u32.to_be_bytes()); // track_ID
        tkhd.extend_from_slice(&0u32.to_be_bytes()); // reserved
        tkhd.extend_from_slice(&(duration as u32).to_be_bytes());
        tkhd.extend_from_slice(&[0u8; 8]); // reserved
        tkhd.extend_from_slice(&0u16.to_be_bytes()); // layer
        tkhd.extend_from_slice(&0u16.to_be_bytes()); // alternate_group
        tkhd.extend_from_slice(&0u16.to_be_bytes()); // volume (video)
        tkhd.extend_from_slice(&0u16.to_be_bytes()); // reserved
        tkhd.extend_from_slice(&0x00010000u32.to_be_bytes());
        tkhd.extend_from_slice(&0u32.to_be_bytes());
        tkhd.extend_from_slice(&0u32.to_be_bytes());
        tkhd.extend_from_slice(&0u32.to_be_bytes());
        tkhd.extend_from_slice(&0x00010000u32.to_be_bytes());
        tkhd.extend_from_slice(&0u32.to_be_bytes());
        tkhd.extend_from_slice(&0u32.to_be_bytes());
        tkhd.extend_from_slice(&0u32.to_be_bytes());
        tkhd.extend_from_slice(&0x40000000u32.to_be_bytes());
        // width/height as 16.16
        tkhd.extend_from_slice(&(width << 16).to_be_bytes());
        tkhd.extend_from_slice(&(height << 16).to_be_bytes());
        append_full_box(&mut trak, b"tkhd", 0, 0x000003, &tkhd);
    }

    let mut mdia = Vec::new();
    {
        let mut mdhd = Vec::with_capacity(24);
        mdhd.extend_from_slice(&0u32.to_be_bytes());
        mdhd.extend_from_slice(&0u32.to_be_bytes());
        mdhd.extend_from_slice(&timescale.to_be_bytes());
        mdhd.extend_from_slice(&(duration as u32).to_be_bytes());
        // language = 'und' → 0x55C4, quality = 0
        mdhd.extend_from_slice(&0x55C4u16.to_be_bytes());
        mdhd.extend_from_slice(&0u16.to_be_bytes());
        append_full_box(&mut mdia, b"mdhd", 0, 0, &mdhd);
    }
    {
        // hdlr
        let mut hdlr = Vec::new();
        hdlr.extend_from_slice(&0u32.to_be_bytes()); // pre_defined
        hdlr.extend_from_slice(b"vide");
        hdlr.extend_from_slice(&[0u8; 12]);
        hdlr.extend_from_slice(b"OxideAV ProRes\0");
        append_full_box(&mut mdia, b"hdlr", 0, 0, &hdlr);
    }

    let mut minf = Vec::new();
    {
        // vmhd
        let mut vmhd = Vec::new();
        vmhd.extend_from_slice(&0u16.to_be_bytes()); // graphicsmode
        vmhd.extend_from_slice(&[0u8; 6]); // opcolor
        append_full_box(&mut minf, b"vmhd", 0, 1, &vmhd);
    }
    {
        // dinf / dref / url  (flag=1 → media in same file)
        let mut dref_content = Vec::new();
        dref_content.extend_from_slice(&1u32.to_be_bytes());
        append_full_box_to(&mut dref_content, b"url ", 0, 1, &[]);
        let mut dinf = Vec::new();
        append_full_box(&mut dinf, b"dref", 0, 0, &dref_content);
        append_box(&mut minf, b"dinf", &dinf);
    }

    let mut stbl = Vec::new();
    {
        // stsd
        let mut stsd_content = Vec::new();
        stsd_content.extend_from_slice(&1u32.to_be_bytes()); // entry_count
        let entry = prores_sample_entry(width, height, fourcc, color);
        stsd_content.extend_from_slice(&entry);
        append_full_box(&mut stbl, b"stsd", 0, 0, &stsd_content);
    }
    {
        // stts — one run, n samples, delta = fps_den (timescale = fps_num)
        let mut stts = Vec::new();
        stts.extend_from_slice(&1u32.to_be_bytes());
        stts.extend_from_slice(&n.to_be_bytes());
        stts.extend_from_slice(&fps_den.to_be_bytes());
        append_full_box(&mut stbl, b"stts", 0, 0, &stts);
    }
    {
        // stsc — one sample per chunk
        let mut stsc = Vec::new();
        stsc.extend_from_slice(&1u32.to_be_bytes());
        stsc.extend_from_slice(&1u32.to_be_bytes()); // first_chunk
        stsc.extend_from_slice(&1u32.to_be_bytes()); // samples_per_chunk
        stsc.extend_from_slice(&1u32.to_be_bytes()); // sample_description_index
        append_full_box(&mut stbl, b"stsc", 0, 0, &stsc);
    }
    {
        // stsz
        let mut stsz = Vec::new();
        stsz.extend_from_slice(&0u32.to_be_bytes()); // sample_size = 0 → table
        stsz.extend_from_slice(&n.to_be_bytes());
        for s in sample_sizes {
            stsz.extend_from_slice(&s.to_be_bytes());
        }
        append_full_box(&mut stbl, b"stsz", 0, 0, &stsz);
    }
    {
        // stco (32-bit) or co64 (64-bit) — one chunk per sample
        let need_co64 = sample_offsets.iter().any(|&o| o > u32::MAX as u64);
        let width_bytes = if need_co64 { 8 } else { 4 };
        let mut co = Vec::with_capacity(4 + sample_offsets.len() * width_bytes);
        co.extend_from_slice(&n.to_be_bytes());
        for &off in sample_offsets {
            if need_co64 {
                co.extend_from_slice(&off.to_be_bytes());
            } else {
                co.extend_from_slice(&(off as u32).to_be_bytes());
            }
        }
        let typ = if need_co64 { b"co64" } else { b"stco" };
        append_full_box(&mut stbl, typ, 0, 0, &co);
    }
    // stss — all samples are sync (ProRes intra)
    {
        let mut stss = Vec::new();
        stss.extend_from_slice(&n.to_be_bytes());
        for i in 1..=n {
            stss.extend_from_slice(&i.to_be_bytes());
        }
        append_full_box(&mut stbl, b"stss", 0, 0, &stss);
    }

    append_box(&mut minf, b"stbl", &stbl);
    append_box(&mut mdia, b"minf", &minf);
    append_box(&mut trak, b"mdia", &mdia);
    append_box(&mut moov, b"trak", &trak);
    write_box(w, b"moov", &moov)
}

fn prores_sample_entry(width: u32, height: u32, fourcc: [u8; 4], color: NclcColor) -> Vec<u8> {
    // [size][fourcc][VisualSampleEntry 78][colr]
    let mut visual = [0u8; 78];
    visual[6] = 0;
    visual[7] = 1; // data_reference_index
    visual[24..26].copy_from_slice(&(width as u16).to_be_bytes());
    visual[26..28].copy_from_slice(&(height as u16).to_be_bytes());
    let dpi = 72u32 << 16;
    visual[28..32].copy_from_slice(&dpi.to_be_bytes());
    visual[32..36].copy_from_slice(&dpi.to_be_bytes());
    visual[40..42].copy_from_slice(&1u16.to_be_bytes()); // frame_count
    // Pascal compressor name
    let name = COMPRESSOR_NAME;
    debug_assert!(name.len() <= 31);
    visual[42] = name.len() as u8;
    visual[43..43 + name.len()].copy_from_slice(name);
    // depth: 24 (no alpha). Apple often uses 32 for 4444+alpha.
    visual[74..76].copy_from_slice(&0x0018u16.to_be_bytes());
    visual[76..78].copy_from_slice(&(-1i16).to_be_bytes());

    // colr / nclc: primaries, transfer, matrix (caller-supplied H.273 codes).
    let mut colr = Vec::with_capacity(18);
    colr.extend_from_slice(b"nclc");
    colr.extend_from_slice(&color.primaries.to_be_bytes());
    colr.extend_from_slice(&color.transfer.to_be_bytes());
    colr.extend_from_slice(&color.matrix.to_be_bytes());
    let colr_box = make_box(b"colr", &colr);

    let body_len = visual.len() + colr_box.len();
    let size = 8 + body_len;
    let mut out = Vec::with_capacity(size);
    out.extend_from_slice(&(size as u32).to_be_bytes());
    out.extend_from_slice(&fourcc);
    out.extend_from_slice(&visual);
    out.extend_from_slice(&colr_box);
    out
}

fn make_box(typ: &[u8; 4], body: &[u8]) -> Vec<u8> {
    let size = 8 + body.len();
    let mut out = Vec::with_capacity(size);
    out.extend_from_slice(&(size as u32).to_be_bytes());
    out.extend_from_slice(typ);
    out.extend_from_slice(body);
    out
}

fn append_box(buf: &mut Vec<u8>, typ: &[u8; 4], body: &[u8]) {
    buf.extend_from_slice(&make_box(typ, body));
}

fn append_full_box(buf: &mut Vec<u8>, typ: &[u8; 4], version: u8, flags: u32, body: &[u8]) {
    let mut full = Vec::with_capacity(4 + body.len());
    full.push(version);
    full.push(((flags >> 16) & 0xff) as u8);
    full.push(((flags >> 8) & 0xff) as u8);
    full.push((flags & 0xff) as u8);
    full.extend_from_slice(body);
    append_box(buf, typ, &full);
}

fn append_full_box_to(buf: &mut Vec<u8>, typ: &[u8; 4], version: u8, flags: u32, body: &[u8]) {
    append_full_box(buf, typ, version, flags, body);
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Read;

    const COLOR: NclcColor = NclcColor {
        primaries: 2,
        transfer: 2,
        matrix: 2,
    };

    fn be32(b: &[u8]) -> u32 {
        u32::from_be_bytes(b[..4].try_into().unwrap())
    }

    fn be64(b: &[u8]) -> u64 {
        u64::from_be_bytes(b[..8].try_into().unwrap())
    }

    /// Top-level atoms as (type, offset, total size).
    fn top_level(path: &Path) -> Vec<([u8; 4], u64, u64)> {
        let mut f = File::open(path).unwrap();
        let len = f.metadata().unwrap().len();
        let mut out = Vec::new();
        let mut pos = 0u64;
        while pos < len {
            f.seek(SeekFrom::Start(pos)).unwrap();
            let mut hdr = [0u8; 16];
            f.read_exact(&mut hdr[..8]).unwrap();
            let typ: [u8; 4] = hdr[4..8].try_into().unwrap();
            let mut size = u64::from(be32(&hdr));
            if size == 1 {
                f.read_exact(&mut hdr[8..16]).unwrap();
                size = be64(&hdr[8..]);
            }
            assert!(size >= 8, "bad atom size at {pos}");
            out.push((typ, pos, size));
            pos += size;
        }
        assert_eq!(pos, len, "atoms do not tile the file");
        out
    }

    fn read_moov(path: &Path, atoms: &[([u8; 4], u64, u64)]) -> Vec<u8> {
        let (_, off, size) = *atoms.iter().find(|a| &a.0 == b"moov").unwrap();
        let mut f = File::open(path).unwrap();
        f.seek(SeekFrom::Start(off)).unwrap();
        let mut buf = vec![0u8; size as usize];
        f.read_exact(&mut buf).unwrap();
        buf
    }

    /// Chunk offsets from the stco or co64 box inside moov.
    fn chunk_offsets(moov: &[u8]) -> (&'static str, Vec<u64>) {
        for (name, w) in [("stco", 4usize), ("co64", 8usize)] {
            if let Some(i) = moov.windows(4).position(|x| x == name.as_bytes()) {
                let n = be32(&moov[i + 8..]) as usize;
                let base = i + 12;
                let offs = (0..n)
                    .map(|k| {
                        let p = base + k * w;
                        if w == 4 {
                            u64::from(be32(&moov[p..]))
                        } else {
                            be64(&moov[p..])
                        }
                    })
                    .collect();
                return (name, offs);
            }
        }
        panic!("no stco/co64");
    }

    fn tmp(name: &str) -> std::path::PathBuf {
        std::env::temp_dir().join(format!("exr_prores_mov_{}_{name}", std::process::id()))
    }

    #[test]
    fn small_file_uses_wide_mdat_and_stco() {
        let path = tmp("small.mov");
        let mut w =
            ProResMovWriter::create(&path, 16, 16, 24, 1, *b"ap4h", COLOR).unwrap();
        w.write_sample(&[1u8; 100]).unwrap();
        w.write_sample(&[2u8; 50]).unwrap();
        w.finish().unwrap();

        let atoms = top_level(&path);
        let types: Vec<_> = atoms.iter().map(|a| a.0).collect();
        assert_eq!(types, vec![*b"ftyp", *b"wide", *b"mdat", *b"moov"]);
        assert_eq!(atoms[1].2, 8);
        assert_eq!(atoms[2].2, 8 + 150);

        let moov = read_moov(&path, &atoms);
        let (kind, offs) = chunk_offsets(&moov);
        assert_eq!(kind, "stco");
        let data = atoms[2].1 + 8;
        assert_eq!(offs, vec![data, data + 100]);
        std::fs::remove_file(&path).ok();
    }

    #[test]
    fn over_4gib_uses_extended_mdat_and_co64() {
        let path = tmp("large.mov");
        let mut w =
            ProResMovWriter::create(&path, 16, 16, 24, 1, *b"ap4h", COLOR).unwrap();
        w.write_sample(&[1u8; 64]).unwrap();
        // Skip past 4 GiB without writing it (sparse file), then add a sample.
        let gap = u64::from(u32::MAX) + 4096;
        w.file.seek(SeekFrom::Current(gap as i64)).unwrap();
        w.write_sample(&[2u8; 64]).unwrap();
        w.finish().unwrap();

        let atoms = top_level(&path);
        let types: Vec<_> = atoms.iter().map(|a| a.0).collect();
        // 'wide' was folded into a 16-byte extended mdat header.
        assert_eq!(types, vec![*b"ftyp", *b"mdat", *b"moov"]);
        let (_, mdat_off, mdat_size) = atoms[1];
        assert!(mdat_size > u64::from(u32::MAX));
        let mut f = File::open(&path).unwrap();
        f.seek(SeekFrom::Start(mdat_off)).unwrap();
        let mut hdr = [0u8; 16];
        f.read_exact(&mut hdr).unwrap();
        assert_eq!(be32(&hdr), 1);

        let moov = read_moov(&path, &atoms);
        let (kind, offs) = chunk_offsets(&moov);
        assert_eq!(kind, "co64");
        let data = mdat_off + 16;
        assert_eq!(offs, vec![data, data + 64 + gap]);
        assert!(offs[1] > u64::from(u32::MAX));
        std::fs::remove_file(&path).ok();
    }
}
