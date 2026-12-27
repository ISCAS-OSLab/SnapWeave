// SPDX-License-Identifier: Apache-2.0
//! Experimental fixed-base + eager private-diff restore control.
//! CHDIFF01 layout follows the public Cloud Hypervisor #9068/#9115 design.
use crate::GuestRegionMmap;
use serde::Deserialize;
use std::convert::TryInto;
use std::fs::File;
use std::io::{self, Read};
use std::os::unix::fs::FileExt;
use std::path::PathBuf;
use std::sync::Arc;
use vm_memory::bitmap::AtomicBitmap;
use vm_memory::guest_memory::FileOffset;
use vm_memory::{GuestAddress, GuestRegionMmap as Region, MmapRegion};

#[derive(Clone, Debug, Deserialize)]
pub struct LinkedSnapshot {
    pub base_path: PathBuf,
    pub diff_path: PathBuf,
    pub regions: Vec<PackedRegion>,
}

#[derive(Clone, Debug, Deserialize)]
pub struct PackedRegion {
    gpa: u64,
    length: u64,
    file_offset: u64,
}

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn end(start: u64, length: u64) -> io::Result<u64> {
    start.checked_add(length).ok_or_else(|| invalid("linked snapshot range overflow"))
}

pub fn create_region(spec: &LinkedSnapshot, gpa: u64, size: usize, prefault: bool)
    -> io::Result<Arc<GuestRegionMmap>>
{
    if !spec.base_path.is_absolute() || !spec.diff_path.is_absolute() {
        return Err(invalid("linked snapshot paths must be absolute"));
    }
    let base = File::open(&spec.base_path)?;
    let base_meta = base.metadata()?;
    if !base_meta.is_file() { return Err(invalid("base is not a regular file")); }
    let mut previous_end = 0;
    for r in &spec.regions {
        if r.length == 0 || (r.gpa | r.length | r.file_offset) % 4096 != 0
            || r.gpa < previous_end || end(r.file_offset, r.length)? > base_meta.len()
        { return Err(invalid("invalid packed base layout")); }
        previous_end = end(r.gpa, r.length)?;
    }
    let layout = spec.regions.iter().find(|r| r.gpa == gpa && r.length == size as u64)
        .ok_or_else(|| invalid("linked snapshot region does not match Guest RAM"))?;
    let mut diff = File::open(&spec.diff_path)?;
    let metadata = diff.metadata()?;
    if !metadata.is_file() || metadata.len() < 16 {
        return Err(invalid("invalid diff file"));
    }
    let mut header = [0u8; 16];
    diff.read_exact(&mut header)?;
    if &header[..8] != b"CHDIFF01" { return Err(invalid("invalid diff magic")); }
    let count = u64::from_le_bytes(header[8..].try_into().unwrap());
    if count > (metadata.len() - 16) / 16 {
        return Err(invalid("diff table exceeds file size"));
    }
    let table_end = end(16, count.checked_mul(16).ok_or_else(|| invalid("table overflow"))?)?;
    let mut entries = Vec::new();
    let mut data_offset = table_end;
    let mut last_end = 0;
    for _ in 0..count {
        let mut entry = [0u8; 16];
        diff.read_exact(&mut entry)?;
        let address = u64::from_le_bytes(entry[..8].try_into().unwrap());
        let length = u64::from_le_bytes(entry[8..].try_into().unwrap());
        let limit = end(address, length)?;
        if length == 0 || (address | length) % 4096 != 0 || address < last_end
            || !spec.regions.iter().any(|r| address >= r.gpa
                && r.gpa.checked_add(r.length).map_or(false, |e| limit <= e))
        { return Err(invalid("diff ranges overlap or lie outside Guest RAM")); }
        entries.push((address, length, data_offset));
        data_offset = end(data_offset, length)?;
        last_end = limit;
    }
    if data_offset != metadata.len() {
        return Err(invalid("diff length does not equal header plus table plus data"));
    }
    let mut flags = libc::MAP_PRIVATE | libc::MAP_NORESERVE;
    if prefault { flags |= libc::MAP_POPULATE; }
    let map = MmapRegion::<AtomicBitmap>::build(
        Some(FileOffset::new(base, layout.file_offset)), size,
        libc::PROT_READ | libc::PROT_WRITE, flags,
    ).map_err(|e| invalid(&format!("base mmap failed: {e}")))?;
    let mut copied = 0;
    for (address, length, offset) in entries {
        if address < gpa || address >= end(gpa, size as u64)? { continue; }
        let local = address - gpa;
        if end(local, length)? > size as u64 { return Err(invalid("diff exceeds region")); }
        // Fresh private mapping, not registered with KVM or shared with another
        // thread yet. Kernel writes trigger ordinary private CoW, including zeros.
        let destination = unsafe {
            std::slice::from_raw_parts_mut(map.as_ptr().add(local as usize), length as usize)
        };
        diff.read_exact_at(destination, offset)?;
        copied += length;
    }
    log::info!("LinkedSnapshot eager restore gpa={:#x} bytes={} private_diff_bytes={} base={}",
               gpa, size, copied, spec.base_path.display());
    let region: GuestRegionMmap = Region::new(map, GuestAddress(gpa))
        .map_err(|e| invalid(&format!("Guest region failed: {e}")))?;
    Ok(Arc::new(region))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use std::time::{SystemTime, UNIX_EPOCH};
    use vm_memory::{Bytes, MemoryRegionAddress};

    #[test]
    fn eager_diff_preserves_zero_pages_gpa_holes_and_private_writes() {
        let dir = std::env::temp_dir().join(format!("linked-restore-{}-{}",
            std::process::id(), SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos()));
        std::fs::create_dir(&dir).unwrap();
        let base = dir.join("base");
        let diff = dir.join("diff");
        let original: Vec<u8> = [0x11, 0x22, 0x33, 0x44].iter()
            .flat_map(|value| vec![*value; 4096]).collect();
        std::fs::write(&base, &original).unwrap();
        let mut file = File::create(&diff).unwrap();
        file.write_all(b"CHDIFF01").unwrap();
        file.write_all(&2u64.to_le_bytes()).unwrap();
        for (gpa, length) in [(4096u64, 4096u64), (20480, 4096)] {
            file.write_all(&gpa.to_le_bytes()).unwrap();
            file.write_all(&length.to_le_bytes()).unwrap();
        }
        file.write_all(&vec![0; 4096]).unwrap();
        file.write_all(&vec![0x99; 4096]).unwrap();
        drop(file);
        let spec = LinkedSnapshot { base_path: base.clone(), diff_path: diff.clone(),
            regions: vec![PackedRegion { gpa: 0, length: 8192, file_offset: 0 },
                          PackedRegion { gpa: 16384, length: 8192, file_offset: 8192 }] };
        let low = create_region(&spec, 0, 8192, false).unwrap();
        let high = create_region(&spec, 16384, 8192, false).unwrap();
        let sibling = create_region(&spec, 0, 8192, false).unwrap();
        let mut bytes = vec![0; 8192];
        low.read_slice(&mut bytes, MemoryRegionAddress(0)).unwrap();
        assert_eq!(bytes[..4096], vec![0x11; 4096]);
        assert_eq!(bytes[4096..], vec![0; 4096]);
        high.read_slice(&mut bytes, MemoryRegionAddress(0)).unwrap();
        assert_eq!(bytes[..4096], vec![0x33; 4096]);
        assert_eq!(bytes[4096..], vec![0x99; 4096]);
        low.write_slice(&[0x77], MemoryRegionAddress(0)).unwrap();
        sibling.read_slice(&mut bytes[..1], MemoryRegionAddress(0)).unwrap();
        assert_eq!(bytes[0], 0x11);
        assert_eq!(std::fs::read(&base).unwrap(), original);
        std::fs::OpenOptions::new().append(true).open(&diff).unwrap()
            .write_all(&[0]).unwrap();
        assert!(create_region(&spec, 0, 8192, false).is_err());
        drop((low, high, sibling));
        std::fs::remove_file(base).unwrap();
        std::fs::remove_file(diff).unwrap();
        std::fs::remove_dir(dir).unwrap();
    }
}
