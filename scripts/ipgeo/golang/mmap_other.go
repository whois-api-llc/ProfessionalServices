//go:build !unix

package wxgeo

import "os"

// Without mmap (Windows) the whole file is read into memory instead.
func mapFile(path string) ([]byte, error) { return os.ReadFile(path) }

func unmapFile([]byte) error { return nil }
