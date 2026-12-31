//! feature_raw_ref_op

#[test]
pub fn test_asm_in_reorganized_header() {
    assert_eq!(unsafe { crate::wrapper::rust_round_trip(7) }, 7);
}

#[test]
pub fn test_asm_with_unused_operands() {
    assert_eq!(unsafe { crate::wrapper::rust_unused_operands(9, 4) }, 5);
}
