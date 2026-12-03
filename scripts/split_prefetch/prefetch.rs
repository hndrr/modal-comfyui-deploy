// Benchmark reader. Each lane owns its file handle and buffer. Never writes model data.
use std::env;
use std::fs::File;
use std::io::{self, ErrorKind};
use std::os::unix::fs::FileExt;
use std::path::PathBuf;
use std::thread;

const LANES: u64 = 4;
const CHUNK: u64 = 4 << 20;
const LIMIT: u64 = 8 << 30;

fn main() -> io::Result<()> {
    let mut remaining = LIMIT;
    let mut files = Vec::new();
    for path in env::args_os().skip(1).map(PathBuf::from) {
        if remaining == 0 { break; }
        let length = path.metadata()?.len().min(remaining);
        files.push((path, length));
        remaining -= length;
    }
    thread::scope(|scope| {
        let mut threads = Vec::new();
        for lane in 0..LANES {
            let files = &files;
            threads.push(scope.spawn(move || -> io::Result<()> {
                let mut buffer = vec![0; CHUNK as usize];
                for (path, length) in files {
                    let reader = File::open(path)?;
                    let mut offset = lane * CHUNK;
                    while offset < *length {
                        let size = CHUNK.min(length - offset) as usize;
                        reader.read_exact_at(&mut buffer[..size], offset)?;
                        offset += LANES * CHUNK;
                    }
                }
                Ok(())
            }));
        }
        for handle in threads {
            handle.join().map_err(|_| io::Error::new(ErrorKind::Other, "reader panicked"))??;
        }
        Ok(())
    })
}
